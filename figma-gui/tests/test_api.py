"""Isolated PostgreSQL schema per test; existing data is never truncated."""
import os
import secrets
import shutil
import subprocess
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4
import jwt
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo, conninfo_to_dict
from backend.app import BACKUP_SCRIPT, COOKIE, HASHER, PG_ENV, connect, create_app, pg_env
from backend.config import Settings
from backend.manage import create_user, migrate, seed_demo

HEADERS={'X-Requested-With':'VoltesseGUI','Origin':'http://localhost:5173'}
@pytest.fixture()
def setup(tmp_path,monkeypatch):
    # Some embedded PostgreSQL protocol adapters ignore startup options.
    # Explicit SET also verifies every tested query uses the isolated schema.
    original_connect=psycopg.connect
    def scoped_connect(conninfo="",**kwargs):
        kwargs.setdefault("prepare_threshold",None)
        conn=original_connect(conninfo,**kwargs)
        opts=conninfo_to_dict(conninfo).get("options", "")
        if opts.startswith("-c search_path=test_"):
            conn.execute("SET search_path TO " + opts.split("=",1)[1])
            conn.commit()
        return conn
    monkeypatch.setattr(psycopg,"connect",scoped_connect)
    url=os.getenv('TEST_DATABASE_URL')
    if not url: pytest.skip('Set TEST_DATABASE_URL to run PostgreSQL integration tests.')
    schema='test_'+uuid4().hex
    with psycopg.connect(url,autocommit=True) as conn: conn.execute(f'CREATE SCHEMA {schema}')
    settings=Settings(make_conninfo(url,options=f'-c search_path={schema}'),secrets.token_urlsafe(48),False,backup_dir=tmp_path/'backups')
    migrate(settings)
    password=secrets.token_urlsafe(20)
    create_user(settings,'tech@example.test','Test Technician','TECHNICIAN',password)
    client=TestClient(create_app(settings),headers=HEADERS)
    yield settings,client,password
    client.close()
    with psycopg.connect(url,autocommit=True) as conn: conn.execute(f'DROP SCHEMA {schema} CASCADE')

def sign_in(client,password,username='tech@example.test'):
    r=client.post('/api/auth/login',json={'username':username,'password':password})
    assert r.status_code==200,r.text
    client.headers['X-CSRF-Token']=r.json()['csrf_token']
    return r

def test_hash_and_no_default_account(setup):
    settings,client,password=setup
    with connect(settings) as conn:
        row=conn.execute('SELECT * FROM technician_user').fetchone()
        assert row['password_hash'].startswith('$argon2id$')
        assert password not in row['password_hash']
        assert HASHER.verify(row['password_hash'],password)
    assert client.post('/api/auth/login',json={'username':'demo@voltesse.test','password':'Demo123!'}).status_code==401

@pytest.mark.parametrize('path',['/auth/me','/live','/sessions','/sessions/1/diagnostics','/settings','/backups'])
def test_data_requires_login(setup,path):
    _,client,_=setup
    assert client.get('/api'+path).status_code==401

def test_wrong_unknown_and_sql_credentials(setup):
    _,client,_=setup
    for name in ['tech@example.test','missing',"' OR 1=1 --"]:
        r=client.post('/api/auth/login',json={'username':name,'password':'incorrect password'})
        assert r.status_code==401
        assert r.json()=={'detail':'Incorrect username or password.'}

def test_cookie_logout_and_replay(setup):
    settings,client,password=setup
    header=sign_in(client,password).headers['set-cookie']
    assert 'HttpOnly' in header and 'SameSite=strict' in header and 'Path=/api' in header
    token=client.cookies.get(COOKIE)
    assert client.get('/api/auth/me').status_code==200
    assert client.post('/api/auth/logout').status_code==200
    client.cookies.set(COOKIE,token,path='/api')
    assert client.get('/api/live').status_code==401
    with connect(settings) as conn: assert conn.execute('SELECT count(*) AS n FROM web_auth_session').fetchone()['n']==0

def test_secure_expired_and_tampered_cookie(setup):
    settings,_,password=setup
    client=TestClient(create_app(replace(settings,secure=True)),base_url='https://localhost',headers=HEADERS)
    assert 'Secure' in sign_in(client,password).headers['set-cookie']
    token=client.cookies.get(COOKIE)
    claims=jwt.decode(token,settings.secret,algorithms=['HS256'],audience='technician-gui')
    claims['exp']=datetime.now(timezone.utc)-timedelta(seconds=1)
    client.cookies.clear()
    client.cookies.set(COOKIE,jwt.encode(claims,settings.secret,algorithm='HS256'),path='/api')
    assert client.get('/api/live').status_code==401
    client.cookies.set(COOKIE,token+'tampered',path='/api')
    assert client.get('/api/live').status_code==401

def test_csrf_origin_header(setup):
    _,client,password=setup
    sign_in(client,password)
    data={'warning_temp':80,'warning_battery':30}
    csrf=client.headers.pop('X-CSRF-Token')
    assert client.put('/api/settings',json=data).status_code==403
    client.headers['X-CSRF-Token']=csrf
    assert client.put('/api/settings',json=data,headers={'Origin':'https://evil.example'}).status_code==403
    client.headers.pop('X-Requested-With')
    assert client.post('/api/auth/logout').status_code==403
    assert client.post('/api/auth/login',json={'username':'tech@example.test','password':password}).status_code==403

def test_persistent_attempt_limit(setup):
    settings,client,password=setup
    for _ in range(5): assert client.post('/api/auth/login',json={'username':'tech@example.test','password':'bad'}).status_code==401
    other=TestClient(create_app(settings),headers=HEADERS)
    assert other.post('/api/auth/login',json={'username':'tech@example.test','password':password}).status_code==429
    with connect(settings) as conn: conn.execute("UPDATE web_login_throttle SET window_start=now()-interval '16 minutes'")
    sign_in(other,password)

def test_persistent_per_user_settings(setup):
    settings,client,password=setup
    sign_in(client,password)
    assert client.put('/api/settings',json={'warning_temp':80,'warning_battery':30}).status_code==200
    assert client.put('/api/settings',json={'warning_temp':900,'warning_battery':30}).status_code==422
    client.post('/api/auth/logout')
    sign_in(client,password)
    assert client.get('/api/settings').json()=={'warning_temp':80,'warning_battery':30}
    create_user(settings,'other','Other','TECHNICIAN',password)
    other=TestClient(create_app(settings),headers=HEADERS)
    other.post('/api/auth/login',json={'username':'other','password':password})
    assert other.get('/api/settings').json()=={'warning_temp':60,'warning_battery':20}

def test_simulation_sessions_and_five_diagnostics(setup):
    settings,client,password=setup
    seed_demo(settings);seed_demo(settings)
    sign_in(client,password)
    result=client.get('/api/live?t=30').json()
    assert result['mode']=='SIMULATION' and result['metrics']['battery']==87.6
    assert len(result['history'])==31
    assert client.get('/api/live?t=121').status_code==422
    sessions=client.get('/api/sessions').json()
    assert len(sessions)==4 and sessions[0]['sample_count']==121
    charts=client.get(f"/api/sessions/{sessions[0]['id']}/diagnostics").json()['charts']
    assert set(charts)=={'efficiency','power_temp','battery','power_rpm','temperature'} and all(charts.values())
    assert client.get('/api/sessions/999999/diagnostics').status_code==404

def test_database_mode_empty_current_stale_and_null(setup):
    settings,_,password=setup
    client=TestClient(create_app(replace(settings,mode='DATABASE')),headers=HEADERS)
    sign_in(client,password)
    assert client.get('/api/live').json()['metrics'] is None
    seed_demo(settings)
    assert client.get('/api/live').json()['metrics'] is None
    with connect(settings) as conn:
        sid=conn.execute("INSERT INTO vehicle_session(driver_identifier) VALUES ('Driver') RETURNING session_id").fetchone()['session_id']
        conn.execute('INSERT INTO telemetry_log(session_id,"timestamp",speed_mph,signal_status) VALUES (%s,now(),22,\'CAN ACTIVE\')',(sid,))
    r=client.get('/api/live').json()
    assert r['metrics']['speed']==22 and r['metrics']['temperature'] is None and r['stale'] is False
    # Missing temperatures show no value, never 0 or an estimate.
    assert r['metrics']['inverter_temp_f'] is None and r['metrics']['battery_temp_f'] is None
    assert r['source_type']=='CAN_BUS'
    with connect(settings) as conn: conn.execute('UPDATE telemetry_log SET motor_temperature=50 WHERE session_id=%s',(sid,))
    r=client.get('/api/live').json()
    assert r['metrics']['temperature']==122.0 and r['history'][-1]['temperature']==122.0
    with connect(settings) as conn: conn.execute("UPDATE vehicle_session SET source_type='SIMULATION' WHERE session_id=%s",(sid,))
    assert client.get('/api/live').json()['source_type']=='SIMULATION'
    with connect(settings) as conn: conn.execute('UPDATE telemetry_log SET "timestamp"=now()-interval \'1 minute\' WHERE session_id=%s',(sid,))
    assert client.get('/api/live').json()['stale'] is True

def test_backup_failure_is_logged(setup,monkeypatch):
    settings,client,password=setup
    sign_in(client,password)
    def fail(*args,**kwargs): raise FileNotFoundError('missing')
    monkeypatch.setattr(subprocess,'run',fail)
    assert client.post('/api/backups').status_code==503
    assert client.get('/api/backups').json()[0]['backup_status']=='FAILED'
    assert not list(settings.backup_dir.glob('*.dump'))

def last_backup(settings):
    with connect(settings) as conn:
        return conn.execute('SELECT * FROM backup_log ORDER BY backup_id DESC LIMIT 1').fetchone()

def test_backup_private_file_and_safe_arguments(setup,monkeypatch):
    if not shutil.which('pg_dump'): pytest.skip('Requires PostgreSQL client tools.')
    settings,client,password=setup
    sign_in(client,password)
    real_run,calls=subprocess.run,[]
    monkeypatch.setattr(subprocess,'run',lambda args,**kw: calls.append(args) or real_run(args,**kw))
    assert client.post('/api/backups').status_code==201
    # The API runs the shared script; the password only travels in the environment.
    assert calls==[[str(BACKUP_SCRIPT),'MANUAL']]
    row=last_backup(settings); f=settings.backup_dir/row['file_reference']
    assert row['backup_type']=='MANUAL' and row['backup_status']=='SUCCESS'
    assert row['file_size_bytes']==f.stat().st_size>0 and f.stat().st_mode & 0o777==0o600

def test_backup_script_scheduled_keep_limit_and_failure(setup,tmp_path):
    if not shutil.which('pg_dump'): pytest.skip('Requires PostgreSQL client tools.')
    settings,_,_=setup
    env=pg_env(settings.database_url)|{'BACKUP_DIR':str(settings.backup_dir),'BACKUP_KEEP':'2'}
    ids=[]
    for _ in range(3):
        ids.append(int(subprocess.run([str(BACKUP_SCRIPT),'SCHEDULED'],env=env,check=True,capture_output=True,text=True).stdout))
        time.sleep(1.1)  # distinct modification times, which decide what is kept
    with connect(settings) as conn:
        rows=conn.execute('SELECT backup_type,backup_status,initiated_by FROM backup_log WHERE backup_id=ANY(%s)',(ids,)).fetchall()
    assert rows==[{'backup_type':'SCHEDULED','backup_status':'SUCCESS','initiated_by':None}]*3
    assert sorted(int(p.name.split('_')[1]) for p in settings.backup_dir.glob('*.dump'))==ids[1:]
    # pg_dump failing: the row says FAILED and no partial file is left.
    (tmp_path/'bin').mkdir(); fake=tmp_path/'bin'/'pg_dump'; fake.write_text('#!/bin/sh\nexit 1\n'); fake.chmod(0o755)
    r=subprocess.run([str(BACKUP_SCRIPT),'SCHEDULED'],env=env|{'PATH':f"{fake.parent}:{env['PATH']}"},capture_output=True,text=True)
    assert r.returncode!=0 and last_backup(settings)['backup_status']=='FAILED'
    assert len(list(settings.backup_dir.glob('*.dump')))==2

def test_deleted_account_blocks_existing_session(setup):
    settings,client,password=setup
    sign_in(client,password)
    with connect(settings) as conn: conn.execute("DELETE FROM technician_user WHERE username='tech@example.test'")
    assert client.get('/api/live').status_code==401

def fake_dump(args,env,**kwargs):
    """Stands in for db/scripts/backup.sh: marks the API's backup row SUCCESS."""
    with psycopg.connect(**{k:env[v] for k,v in PG_ENV.items() if v in env}) as conn:
        conn.execute("UPDATE backup_log SET backup_status='SUCCESS' WHERE backup_id=%s",(env['BACKUP_ID'],))

def two_sessions(settings):
    with connect(settings) as conn:
        ids=[conn.execute("INSERT INTO vehicle_session(status) VALUES ('COMPLETED') RETURNING session_id").fetchone()['session_id'] for _ in range(2)]
        for sid in ids:
            conn.execute('INSERT INTO telemetry_log(session_id,"timestamp",speed_mph) SELECT %s,now(),g FROM generate_series(1,3) g',(sid,))
    return ids

def counts(settings):
    with connect(settings) as conn:
        return (conn.execute('SELECT count(*) AS n FROM vehicle_session').fetchone()['n'],
                conn.execute('SELECT count(*) AS n FROM telemetry_log').fetchone()['n'],
                conn.execute('SELECT count(*) AS n FROM deletion_audit').fetchone()['n'])

def admin_client(settings,password):
    create_user(settings,'admin@example.test','Test Admin','ADMIN',password)
    client=TestClient(create_app(settings),headers=HEADERS)
    sign_in(client,password,'admin@example.test')
    return client

def test_technician_cannot_delete(setup):
    settings,client,password=setup
    s1,s2=two_sessions(settings)
    sign_in(client,password)
    assert client.delete(f'/api/sessions/{s1}').status_code==403
    assert client.post('/api/sessions/delete',json={'session_ids':[s1,s2]}).status_code==403
    assert client.post('/api/sessions/delete-all',json={'confirm':'DELETE ALL SESSIONS'}).status_code==403
    assert counts(settings)==(2,6,0)

def test_delete_all_requires_confirmation(setup,monkeypatch):
    settings,_,password=setup
    two_sessions(settings)
    monkeypatch.setattr(subprocess,'run',fake_dump)
    admin=admin_client(settings,password)
    assert admin.post('/api/sessions/delete-all').status_code==422
    assert admin.post('/api/sessions/delete-all',json={'confirm':'yes'}).status_code==400
    assert counts(settings)==(2,6,0)

def test_delete_all_backs_up_and_audits(setup,monkeypatch):
    settings,_,password=setup
    ids=two_sessions(settings)
    monkeypatch.setattr(subprocess,'run',fake_dump)
    admin=admin_client(settings,password)
    r=admin.post('/api/sessions/delete-all',json={'confirm':'DELETE ALL SESSIONS'})
    assert r.status_code==200 and r.json()['deleted_count']==2 and r.json()['telemetry_rows_deleted']==6
    assert counts(settings)==(0,0,1)
    with connect(settings) as conn:
        audit=conn.execute('SELECT * FROM deletion_audit').fetchone()
        backup=conn.execute('SELECT * FROM backup_log WHERE backup_id=%s',(audit['backup_id'],)).fetchone()
    assert audit['username']=='admin@example.test' and audit['action']=='DELETE_ALL'
    assert audit['session_ids']==ids and audit['sessions_deleted']==2 and audit['telemetry_rows_deleted']==6
    assert backup['backup_status']=='SUCCESS'

def test_batch_and_single_delete_audit(setup,monkeypatch):
    settings,_,password=setup
    s1,s2=two_sessions(settings)
    s3,_=two_sessions(settings)
    monkeypatch.setattr(subprocess,'run',fake_dump)
    admin=admin_client(settings,password)
    r=admin.post('/api/sessions/delete',json={'session_ids':[s1,s2,999999]})
    assert r.json()['deleted_count']==2 and r.json()['telemetry_rows_deleted']==6 and r.json()['backup_id']
    assert admin.delete(f'/api/sessions/{s3}').status_code==200
    assert admin.delete('/api/sessions/999999').status_code==404
    assert counts(settings)==(1,3,2)
    with connect(settings) as conn:
        rows=conn.execute('SELECT action,session_ids,backup_id FROM deletion_audit ORDER BY audit_id').fetchall()
    assert rows[0]['action']=='DELETE_BATCH' and rows[0]['session_ids']==[s1,s2] and rows[0]['backup_id']
    assert rows[1]=={'action':'DELETE_ONE','session_ids':[s3],'backup_id':None}

def test_failed_backup_blocks_delete(setup,monkeypatch):
    settings,_,password=setup
    s1,s2=two_sessions(settings)
    def fail(*args,**kwargs): raise subprocess.CalledProcessError(1,'pg_dump')
    monkeypatch.setattr(subprocess,'run',fail)
    admin=admin_client(settings,password)
    assert admin.post('/api/sessions/delete',json={'session_ids':[s1,s2]}).status_code==503
    assert admin.post('/api/sessions/delete-all',json={'confirm':'DELETE ALL SESSIONS'}).status_code==503
    assert counts(settings)==(2,6,0)

def test_unusable_backup_folder_blocks_delete(setup):
    settings,_,password=setup
    two_sessions(settings)
    bad=replace(settings,backup_dir=Path('/dev/null/backups'))
    create_user(settings,'admin@example.test','Test Admin','ADMIN',password)
    admin=TestClient(create_app(bad),headers=HEADERS)
    sign_in(admin,password,'admin@example.test')
    assert admin.post('/api/sessions/delete-all',json={'confirm':'DELETE ALL SESSIONS'}).status_code==503
    assert counts(settings)==(2,6,0)

def test_wildcard_origin_is_refused(monkeypatch):
    monkeypatch.setenv('AUTH_SECRET',secrets.token_urlsafe(48))
    monkeypatch.setenv('DATABASE_URL','postgresql://user@localhost/db')
    monkeypatch.setenv('ALLOWED_ORIGINS','https://pi.example,*')
    with pytest.raises(RuntimeError,match='exact origins'): Settings.from_env()
    monkeypatch.setenv('ALLOWED_ORIGINS','https://pi.example')
    assert Settings.from_env().origins==('https://pi.example',)
