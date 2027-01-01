"""Host-only controller. No Docker socket in application containers."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import time
import manage

STATE = Path('/var/lib/bnb-monitor-archive')
EXEC = ['docker','compose','exec','-T','web','python','-u','archive_auto.py']


def save(state):
    tmp = STATE/'state.tmp'
    with tmp.open('w') as stream:
        json.dump(state,stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, STATE/'state.json')
    fd = os.open(STATE,os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def notify(state):
    code = """from app import db
from operations import notice
import sys
with db() as c:
    notice(c,'archive:pause:'+sys.argv[1],'Автоархив приостановлен. Этап: '+sys.argv[2]+'. Проверьте archive_runner.py status и журнал systemd.')
"""
    try:
        subprocess.run(EXEC[:-1]+['-c',code,str(state['at']),state['stage']],
                       check=True,timeout=40)
    except Exception:
        print('Не удалось поставить уведомление в очередь.',flush=True)


def failed(state,stage,permanent=False):
    n = int(state.get('failures',0))+1
    now = time.time()
    state.update(failures=n,stage=stage,at=now,paused=permanent or n>=3,
                 retry=now+min(3600,600*2**min(n-1,4)),permanent=permanent)
    save(state)
    print('Автоархив:',json.dumps(state),flush=True)
    if state['paused']:
        notify(state)
    return 1


def preflight():
    head = manage.run(['git','rev-parse','--verify','HEAD'],True).strip()
    if not head or manage.run(['git','status','--porcelain','--untracked-files=no'],True).strip():
        raise RuntimeError('Не удалось проверить чистое рабочее дерево Git.')
    return head


def guarded(state):
    stage = 'lock'
    try:
        # Keep the SAME process holding flock until verification and move finish.
        with subprocess.Popen(EXEC+['guarded'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                              text=True,bufsize=1) as proc:
            try:
                line = proc.stdout.readline().strip()
                if line == 'ARCHIVE_READY_V2':
                    stage = 'backup'
                    folder = manage.backup(online=True)
                    stage = 'verify'
                    manage.verify_backup(folder)
                    stage = 'apply'
                    proc.stdin.write('VERIFIED\n')
                    proc.stdin.flush()
            finally:
                proc.stdin.close()  # EOF aborts before apply on any backup failure
                for line in proc.stdout:
                    print(line.rstrip(),flush=True)
            result = proc.wait()
        if stage=='lock' and result==0 and line:
            raise RuntimeError('Unexpected archive response')
        if result in (11,12):
            return 11
        if result:
            raise RuntimeError('archive process failed')
        return 0
    except Exception as exc:
        print(stage,type(exc).__name__,flush=True)
        return failed(state,stage,stage=='verify')


def cycle(state):
    if state.get('paused') or state.get('retry',0)>time.time():
        print('Пауза автоархива:',json.dumps(state))
        return 0
    try:
        preflight()
    except Exception:
        return failed(state,'git',True)
    try:
        # Refuse to operate with a pre-upgrade worker or stale app image.
        for service in ('web','worker'):
            subprocess.run(['docker','compose','exec','-T',service,'python','-c',
                            'import archive_gate; assert hasattr(archive_gate,"gate")'],
                           check=True,timeout=30)
        code = subprocess.run(EXEC+['prepare']).returncode
    except Exception:
        return failed(state,'preflight')
    if code == 10:
        result = guarded(state)
        if result == 11:
            print('Архив отложен: есть операция или синхронизация.')
            return 0
        if result:
            return result
    elif code == 12:
        return 0  # CU pause is not a successful retry
    elif code:
        return failed(state,'prepare',code==13)
    save({'failures':0,'last_ok':time.time()})
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action',choices=['run','status','resume'])
    action = parser.parse_args().action
    os.umask(0o077)
    os.chdir(manage.ROOT)
    STATE.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (STATE/'runner.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            print('Другой запуск ещё работает.')
            return 0
        file = STATE/'state.json'
        state = json.loads(file.read_text()) if file.exists() else {}
        if action=='status':
            print(json.dumps(state,indent=2))
            return 0
        if action=='resume':
            preflight()
            save({'failures':0,'resume_at':time.time()})
            print('Пауза сброшена. Таймер не изменён. Журнал переноса сохранён.')
            return 0
        return cycle(state)


if __name__=='__main__':
    raise SystemExit(main())
