#!/usr/bin/env python3
import os, time
LOG = '/var/log/monarch-start-catcher.log'
def cmd(pid):
    try:
        with open('/proc/%s/cmdline' % pid, 'rb') as f:
            return f.read().replace(b'\0', b' ').decode('utf-8', 'replace').strip()
    except Exception:
        return ''
def ppid(pid):
    try:
        with open('/proc/%s/stat' % pid) as f:
            s = f.read()
        return int(s[s.rindex(')') + 2:].split()[1])
    except Exception:
        return 0
seen = set()
with open(LOG, 'a') as log:
    log.write('=== catcher start %s\n' % time.strftime('%Y-%m-%dT%H:%M:%S')); log.flush()
    while True:
        try: pids = [p for p in os.listdir('/proc') if p.isdigit()]
        except Exception: pids = []
        for pid in pids:
            c = cmd(pid)
            if not c or 'incus' not in c or not ('start' in c or 'restart' in c):
                continue
            key = (pid, c)
            if key in seen: continue
            seen.add(key)
            out = ['=== %s pid=%s cmd=%s' % (time.strftime('%Y-%m-%dT%H:%M:%S'), pid, c)]
            cur, d = int(pid), 0
            while cur > 1 and d < 6:
                out.append('   [%d] pid=%d %s' % (d, cur, cmd(cur)))
                cur = ppid(cur); d += 1
            log.write('\n'.join(out) + '\n'); log.flush()
        if len(seen) > 2000: seen.clear()
        time.sleep(0.5)
