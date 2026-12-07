from pathlib import Path
import hashlib, json
from jsonschema import Draft202012Validator, FormatChecker
p=Path(__file__).resolve().parent
for line in (p/'SHA256SUMS').read_text().splitlines():
    h, name=line.split('  ',1)
    assert hashlib.sha256((p/name).read_bytes()).hexdigest()==h,name
for f in sorted((p/'fixtures').glob('*.json')):
    s=json.loads((p/(f.name.split('.')[0]+'.schema.json')).read_text())
    Draft202012Validator.check_schema(s)
    ok=Draft202012Validator(s,format_checker=FormatChecker()).is_valid(json.loads(f.read_text()))
    assert ok==('.valid.' in f.name),f
x=json.loads((p/'fixtures/task.valid.json').read_text()); u=x['upstream']; kind,k=u['event_id'].split(':',1)
a=[x['source'],x['repository'],u['repository'],u['ref'],u['from_sha'],u['to_sha'],kind,k]
assert x['task_id']=='task-'+hashlib.sha256(json.dumps(a,separators=(',',':'),ensure_ascii=True).encode()).hexdigest()
print('contract hashes, fixtures and task_id OK')
