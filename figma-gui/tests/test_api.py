"""Isolated PostgreSQL schema per test; existing data is never truncated."""
import os
import secrets
import shutil
import subprocess
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4
import jwt
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo, conninfo_to_dict
from backend.app import COOKIE, HASHER, connect, create_app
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
    assert r['source_type']=='CAN_BUS'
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

def test_backup_private_file_and_safe_arguments(setup,monkeypatch):
    settings,client,password=setup
    sign_in(client,password)
    def fake_dump(args,**kwargs):
        assert args[0]=='pg_dump' and settings.database_url not in args
        Path(args[-1]).write_bytes(b'test only')
    monkeypatch.setattr(subprocess,'run',fake_dump)
    assert client.post('/api/backups').status_code==201
    assert client.get('/api/backups').json()[0]['backup_status']=='SUCCESS'
    assert list(settings.backup_dir.glob('*.dump'))[0].stat().st_mode & 0o777==0o600

def test_real_pg_dump(setup):
    if not shutil.which('pg_dump'): pytest.skip('Requires PostgreSQL client tools.')
    _,client,password=setup
    sign_in(client,password)
    assert client.post('/api/backups').status_code==201

def test_backup_restores_and_matches(setup,tmp_path):
    if not all(shutil.which(t) for t in ('pg_dump','pg_restore','psql')): pytest.skip('Requires PostgreSQL client tools.')
    settings,client,password=setup
    two_sessions(settings)
    sign_in(client,password)
    assert client.post('/api/backups').status_code==201
    dump=next(settings.backup_dir.glob('*.dump'))
    scripts=Path(__file__).resolve().parents[2]/'db'/'scripts'
    url=os.environ['TEST_DATABASE_URL']
    source=conninfo_to_dict(url)['dbname']
    target='voltesse_restore_'+uuid4().hex[:8]
    run=lambda *a: subprocess.run([str(scripts/a[0]),*a[1:]],env=os.environ|{'DATABASE_URL':url},capture_output=True,text=True)
    try:
        r=run('restore.sh',str(dump),target)
        assert r.returncode==0,r.stderr
        r=run('compare.sh',source,target)
        assert r.returncode==0 and 'tables match' in r.stdout,r.stdout+r.stderr
        assert run('restore.sh',str(dump),target).returncode==1   # target now has tables
        assert run('restore.sh',str(dump),source).returncode==1   # never the configured database
        bad=tmp_path/'bad.dump'; bad.write_bytes(b'not a backup')
        assert run('restore.sh',str(bad),target+'x').returncode==1
        with connect(settings) as conn: conn.execute('DELETE FROM telemetry_log WHERE session_id=(SELECT min(session_id) FROM vehicle_session)')
        assert run('compare.sh',source,target).returncode==1      # a real difference is reported
    finally:
        with psycopg.connect(url,autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS {target}')
            conn.execute(f'DROP DATABASE IF EXISTS {target}x')

def test_deleted_account_blocks_existing_session(setup):
    settings,client,password=setup
    sign_in(client,password)
    with connect(settings) as conn: conn.execute("DELETE FROM technician_user WHERE username='tech@example.test'")
    assert client.get('/api/live').status_code==401

def fake_dump(args,**kwargs):
    Path(args[-1]).write_bytes(b'test only')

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

def test_live_stream_requires_login_and_trusted_origin(setup):
    from fastapi import WebSocketDisconnect
    _,client,password=setup
    with pytest.raises(WebSocketDisconnect):  # no login cookie
        with client.websocket_connect('/api/ws/telemetry'): pass
    sign_in(client,password)
    with pytest.raises(WebSocketDisconnect):  # signed in, but opened by another website
        with client.websocket_connect('/api/ws/telemetry',headers={'Origin':'https://evil.example'}): pass
    with client.websocket_connect('/api/ws/telemetry'): pass  # signed in from the app: accepted

def test_logout_closes_live_stream(setup):
    from fastapi import WebSocketDisconnect
    _,client,password=setup
    with client:  # one event loop for the stream and the logout request
        sign_in(client,password)
        with client.websocket_connect('/api/ws/telemetry') as ws:
            assert client.post('/api/auth/logout').status_code==200
            with pytest.raises(WebSocketDisconnect) as closed: ws.receive_text()
            assert closed.value.code==1008
        with pytest.raises(WebSocketDisconnect):  # the old login can't reopen it
            with client.websocket_connect('/api/ws/telemetry'): pass


def test_diagnostics_downsamples_long_sessions(setup):
    from datetime import datetime, timedelta, timezone
    from backend.db import connect
    settings, client, password = setup
    sign_in(client, password)
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with connect(settings) as conn:
        sid = conn.execute(
            "INSERT INTO vehicle_session (source_type, status, start_timestamp) VALUES ('TEST', 'COMPLETED', %s) RETURNING session_id",
            (start,),
        ).fetchone()['session_id']
        rows = [
            (sid, start + timedelta(seconds=i), 50.0, 3000, 90.0 - i * 0.01, 40.0 + i * 0.01, 1000.0, i * 0.1)
            for i in range(2500)
        ]
        with conn.cursor() as cur:
            cur.executemany(
                'INSERT INTO telemetry_log (session_id,"timestamp",speed_mph,motor_rpm,battery_percent,motor_temperature,power_draw_watts,trip_distance_km) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)',
                rows,
            )
    r = client.get(f'/api/sessions/{sid}/diagnostics')
    assert r.status_code == 200
    charts = r.json()['charts']
    assert 0 < len(charts['battery']) <= 1500
    assert 0 < len(charts['temperature']) <= 1500
    # Verify data spans past row 2000 (249.9 km / 1.609344 ~= 155.3 mi, 2499 s / 60 ~= 41.6 min)
    assert charts['battery'][-1]['x'] > 140.0
    assert charts['temperature'][-1]['x'] > 38.0
