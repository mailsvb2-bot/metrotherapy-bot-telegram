"""Exercise actual legacy user diagnostics and weather behavior on isolated state."""
from datetime import datetime, timezone
from contextlib import contextmanager
import sqlite3
import urllib.error
import pytest
from services import state_log, weather
from services.db import db


def test_state_log_bounds_json_and_user_isolation(monkeypatch):
    user=1201
    stamps=iter(['2026-01-02T07:00:00+00:00','2026-01-02T09:00:00+00:00','2026-01-02T10:00:00+00:00','2026-01-02T11:00:00+00:00'])
    monkeypatch.setattr(state_log,'utcnow_iso',lambda: next(stamps))
    state_log.log_state(0,'ignored')
    state_log.log_state(user,'  ', {'x': 'проверка'})
    state_log.log_state(user,'a'*80, {'invalid': object()})
    state_log.log_state(user+1,'foreign')
    state_log.log_state(user,'good')
    with db() as conn:
        conn.execute('INSERT INTO user_state_log(user_id,state,ts,meta) VALUES(?,?,?,?)',(user,'legacy','2026-01-02T12:00:00+00:00','not-json'))
    assert state_log.fetch_last(0)==[]
    assert state_log.fetch_last(user,0)==[{'ts':'2026-01-02T12:00:00+00:00','state':'legacy','meta':'not-json'}]
    result=state_log.fetch_last(user,'bad')
    assert [r['state'] for r in result]==['legacy','good','a'*64,'unknown']
    assert result[-1]['meta']=={'x':'проверка'} and result[-2]['meta'] is None
    assert state_log.fetch_last(user+1)[0]['state']=='foreign'
    assert state_log.activity_spans([])=={} and state_log.activity_spans([0])=={}
    all_rows=state_log.activity_spans([user,user+1])
    assert all_rows[user]['events']==4 and all_rows[user]['span_sec']==18000
    assert all_rows[user+1]['events']==1 and all_rows[user+1]['span_sec']==0
    start='2026-01-02T09:00:00+00:00'; end='2026-01-02T12:00:00+00:00'
    assert state_log.activity_spans([user],start,end)[user]['events']==2
    assert state_log.activity_spans([user],start)[user]['events']==3
    assert state_log.activity_spans([user],end_ts=end)[user]['events']==3
    assert state_log.recent_hour_local(user,'Europe/Moscow')==15
    assert state_log.recent_hour_local(user,'Invalid/Zone')==12
    assert state_log.recent_hour_local(0,'UTC') is None
    assert state_log.recent_hour_local(999991,'UTC') is None


def test_state_log_today_and_database_error(monkeypatch):
    uid=1222
    timestamp=datetime.now(timezone.utc).replace(microsecond=0)
    with db() as conn:
        conn.execute('INSERT INTO user_state_log(user_id,state,ts) VALUES(?,?,?)',(uid,'today',timestamp.isoformat()))
    assert state_log.first_hour_today_local(uid,'UTC')==timestamp.hour
    assert state_log.first_hour_today_local(uid,'Bad/Zone')==timestamp.hour
    assert state_log.first_hour_today_local(0,'UTC') is None
    assert state_log.first_hour_today_local(999991,'UTC') is None
    with db() as conn:
        conn.execute('INSERT INTO user_state_log(user_id,state,ts) VALUES(?,?,?)',(uid,'legacy','invalid'))
    assert state_log.recent_hour_local(uid,'UTC') is None
    assert state_log.activity_spans([uid])[uid]['span_sec']==0
    @contextmanager
    def unavailable():
        raise sqlite3.OperationalError('unavailable')
        yield
    monkeypatch.setattr(state_log,'db',unavailable)
    state_log.log_state(uid,'must not propagate')
    assert state_log.fetch_last(uid)==[]
    assert state_log.activity_spans([uid])=={}
    assert state_log.recent_hour_local(uid,'UTC') is None
    assert state_log.first_hour_today_local(uid,'UTC') is None


@pytest.fixture
def clean_weather(monkeypatch):
    monkeypatch.setattr(weather,'_WEATHER_CACHE',{})
    monkeypatch.setattr(weather,'_GEO_FAIL_CACHE',{})
    def no_network(*args, **kwargs):
        raise AssertionError('external HTTP must be stubbed')
    monkeypatch.setattr(weather,'_http_get_json',no_network)
    return weather


def test_weather_city_location_validation_and_cache(clean_weather,monkeypatch):
    w=clean_weather; uid=1231
    assert 'геолокацию' in w.get_weather_text(uid)
    assert not w.set_city(uid,' ')[0]
    assert not w.set_location(uid,91,0)[0]
    assert not w.set_location(uid,0,181)[0]
    monkeypatch.setattr(w,'_http_get_json',lambda *a,**k:{})
    assert not w.set_city(uid,'Unknown')[0]
    monkeypatch.setattr(w,'_http_get_json',lambda *a,**k:{'results':[{'latitude': 55,'longitude': 37,'name':'М','country':'Р'}]})
    assert w.set_city(uid,' M ') == (True,'М, Р')
    with db() as conn: assert w._get_user_place(conn,uid)==('М, Р',55,37)
    calls=[]
    def forecast(url,*a,**k):
        calls.append(url)
        return {'current':{'temperature_2m':-2,'weather_code':3,'wind_speed_10m':4,'time':'2026-01-02T12:00'},'hourly':{'time':['bad','2026-01-02T09:00','2026-01-02T19:00'],'temperature_2m':[0,-3,1],'weather_code':[0,71,95],'wind_speed_10m':[0,2,7],'precipitation_probability':[0,20,60]},'daily':{'time':['','bad','2026-01-02','2026-01-03'],'temperature_2m_min':[None,None,-5,-4],'temperature_2m_max':[None,None,2,3],'weather_code':[None,None,71,61],'precipitation_probability_max':[None,None,20,80]}}
    monkeypatch.setattr(w,'_http_get_json',forecast)
    result=w.get_weather_text(uid)
    assert 'М, Р' in result and '-3°' in result and '+1°' in result and 'осадки 80%' in result and 'timezone=auto' in calls[0]
    assert w.get_weather_text(uid)==result and len(calls)==1
    assert w.set_location(uid,52,13)[0]
    assert not w._WEATHER_CACHE
    assert 'Ваше местоположение' in w.get_weather_text(uid) and len(calls)==2
    assert w._format_temp(None)=='—' and w._weather_code_ru(1000)=='погода переменная'


def test_weather_provider_failures_are_distinct(clean_weather,monkeypatch):
    w=clean_weather; uid=1232; calls=[]
    def fail(*a,**k):
        calls.append(1)
        raise urllib.error.URLError('synthetic')
    monkeypatch.setattr(w,'_http_get_json',fail)
    assert 'временно недоступен' in w.set_city(uid,'London')[1]
    assert not w.set_city(uid,'london')[0] and len(calls)==1
    monkeypatch.setattr(w,'_http_get_json',lambda *a,**k:{'results':[{'latitude':100,'longitude':1,'name':'bad'}]})
    assert 'некорректные' in w.set_city(uid,'bad')[1]
    assert w._geocode_city(' ') == (None,None,None)
    assert w.set_location(uid,51,0)[0]
    monkeypatch.setattr(w,'_http_get_json',fail)
    assert 'временно недоступен' in w.get_weather_text(uid)
    monkeypatch.setattr(w,'_http_get_json',lambda *_a,**_k:{'current': {'time':'bad'}})
    pack=w._build_forecast(51,0)
    assert pack.now=='—, —' and pack.tomorrow=='—' and pack.week=='—'
    assert 'Ваше местоположение' in w.get_weather_text(uid)


@pytest.mark.parametrize('error,message',[('no such table: user_settings','не инициализирована'),('database busy','Не удалось сохранить')])
def test_weather_location_database_error(clean_weather,monkeypatch,error,message):
    w=clean_weather
    @contextmanager
    def unavailable():
        raise sqlite3.OperationalError(error)
        yield
    monkeypatch.setattr(w,'get_db',unavailable)
    monkeypatch.setattr(w,'_geocode_city',lambda _: (10,20,'place'))
    assert message in w.set_location(1233,3,4)[1]
    assert message in w.set_city(1233,'place')[1]
