import sys, os, subprocess, tempfile
from pathlib import Path
from unittest.mock import patch
import local_key as k, manual_deepseek as m
def invoke(*args):
    with patch.object(sys,'argv',['manual_deepseek.py',*args]),patch.object(m,'main',side_effect=lambda args: 0 if os.environ[k.ENV]=='offline-test-value' else 1) as fake:
        rc=m.run()
        assert fake.call_count==(1 if "--sample" in args else 0)
        return rc
os.environ.pop(k.ENV,None)
if len(sys.argv)>1:
    k.STORE=Path(sys.argv[1])
    assert invoke('--status')==0
    assert invoke("--sample")==0 and k.ENV not in os.environ
    print('PASS  separate process: automatic reuse + environment cleanup')
else:
    with tempfile.TemporaryDirectory() as folder:
        k.STORE=Path(folder)/'test.dpapi'
        with patch.object(k,'getpass',return_value='offline-test-value'),patch.object(sys.stdin,'isatty',return_value=True):
            assert invoke('--configure')==0
        assert b'offline-test-value' not in k.STORE.read_bytes()
        print('PASS  configure only + ciphertext check',flush=True)
        subprocess.run([sys.executable,'-B',__file__,str(k.STORE)],check=True)
        k.STORE.write_bytes(b'corrupt')
        with patch.object(m,'main') as client,patch.object(sys,'argv',['manual_deepseek.py','--sample']):
            assert m.run()==2 and not client.called
        print('PASS  damaged key blocked | real API requests: 0')
