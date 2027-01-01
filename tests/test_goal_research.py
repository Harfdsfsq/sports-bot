from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services.goal_research import GoalHistory, result_row, normalize_result, fit_model, predict, over25

NOW = datetime(2026, 10, 18, 10, tzinfo=UTC)


@pytest.fixture(autouse=True)
def isolate_recovery_budgets(monkeypatch):
    # Workflow settings must not change the default contract of fake-client tests.
    # Tests for configured budgets set their intended value explicitly below.
    monkeypatch.delenv('DAILY_RESULT_DETAIL_REQUESTS_PER_RUN', raising=False)
    monkeypatch.delenv('DAILY_RESULT_BACKFILL_DATES_PER_RUN', raising=False)


@pytest.mark.parametrize('case', ['alias', 'shift', 'conflict', 'ambiguous', 'exact_conflict', 'exact_consistent', 'exact_disagrees', 'wrong_squad', 'wrong_time'])
def test_result_recovery_requires_unique_safe_identity(tmp_path,case):
    h=GoalHistory(tmp_path/'history.json');kickoff=NOW-timedelta(days=1)
    f={'version':'opponent-poisson-research-v1','home':'tsg hoffenheim','away':'bayer leverkusen',
       'kickoff':kickoff.isoformat(),'created_at':(kickoff-timedelta(hours=2)).isoformat(),
       'p_over25':.5,'baseline_over25':.5,'status':'pending'}
    h.data['forecasts']['f']=f
    r=result_row('League','TSG 1899 Hoffenheim' if case!='wrong_squad' else 'TSG Hoffenheim U19',
                 'Bayer Leverkusen',kickoff+timedelta(minutes=5 if case=='shift' else 60 if case=='wrong_time' else 0),2,1,'test')
    r['observed_at']=NOW.isoformat();r['conflict']=case=='conflict';h.data['results'][r['id']]=r
    if case in {'ambiguous','exact_conflict','exact_consistent','exact_disagrees'}:
        other=dict(r,id='other',kickoff=(kickoff+timedelta(minutes=1)).isoformat());h.data['results']['other']=other
        if case.startswith('exact_'):
            f['home']=r['home']
            other['conflict']=case=='exact_conflict'
            if case=='exact_disagrees':other['hg']=5
    summary=h.run_research([],NOW)
    assert summary['resolved']==(1 if case in {'alias','shift','exact_consistent'} else 0)
    if case in {'alias','shift','exact_consistent'}:assert f['total']==3
    else:assert summary['overdue_reasons'] and 'total' not in f


@pytest.mark.parametrize('configured,expected', [(None,2), ('4',4), ('99',4), ('0',0)])
def test_result_backfill_is_bounded_and_keeps_conflicts_quarantined(tmp_path,monkeypatch,configured,expected):
    if configured is not None:
        monkeypatch.setenv('DAILY_RESULT_BACKFILL_DATES_PER_RUN', configured)
    import asyncio
    from app.services.settlement import SettlementService
    h=GoalHistory(tmp_path/'history.json')
    for i in range(1,5):
        dt=NOW-timedelta(days=i)
        h.data['forecasts'][str(i)]={'version':'test','home':'Home','away':'Away','kickoff':dt.isoformat(),
                                    'created_at':(dt-timedelta(hours=1)).isoformat(),'status':'pending'}
    calls=[]
    async def fetch(service,start,end,*,max_requests=None):
        calls.append((start,end,max_requests));service.sstats_fetch_stats={'requests':1,'complete':True}
        return []
    monkeypatch.setattr(SettlementService,'_fetch_sstats_rows',fetch)
    settings=SimpleNamespace(sstats_api_key='fake')
    assert len(asyncio.run(h.refresh_overdue_results(settings,NOW))['dates'])==expected
    assert len(asyncio.run(h.refresh_overdue_results(settings,NOW))['dates'])==min(expected,4-expected)
    assert len(asyncio.run(h.refresh_overdue_results(settings,NOW))['dates'])==0
    assert len(calls)==(4 if expected else 0) and all(a==b and cap==3 for a,b,cap in calls)
    assert all(f['status']=='pending' for f in h.data['forecasts'].values())


def dataset():
    # Distinct identities and dates; attack/defence effects are recoverable.
    return [result_row('League', f'Team {h}', f'Team {a}', NOW - timedelta(days=100-i),
                       3 if h == 0 else 1, 2 if a == 0 else 0, 'test')
            for i, (h,a) in enumerate(( (h,a) for _ in range(8) for h in range(4) for a in range(4) if h != a ))]


def test_normalization_uses_regulation_not_et_and_rejects_unfinished():
    row={'status':'FINISHED','utcDate':(NOW-timedelta(days=1)).isoformat(),
         'homeTeam':{'name':'Home'},'awayTeam':{'name':'Away'},'competition':{'code':'League'},
         'score':{'duration':'EXTRA_TIME','regularTime':{'home':1,'away':1},'fullTime':{'home':3,'away':2}}}
    assert normalize_result('football_data',row)['hg'] == 1
    row['status']='IN_PLAY'
    assert normalize_result('football_data',row) is None
    row={'matchIsFinished':True,'team1':{'teamName':'Home'},'team2':{'teamName':'Away'},
         'matchDateTimeUTC':(NOW-timedelta(days=1)).isoformat(),
         'matchResults':[{'resultTypeKind':'HalfTime','pointsTeam1':0,'pointsTeam2':0}]}
    assert normalize_result('openligadb',row,'League') is None
    row={'statusName':'Finished','homeTeam':{'name':'Home'},'awayTeam':{'name':'Away'},
         'date':(NOW-timedelta(days=1)).isoformat(),'homeFTResult':1,'awayFTResult':2,
         'homeResult':5,'awayResult':4,'season':{'league':{'id':123}}}
    r=normalize_result('sstats',row)
    assert (r['hg'],r['ag'],r['league']) == (1,2,'sstats:123')
    row['homeFTResult']=None
    assert normalize_result('sstats',row) is None


def test_history_deduplicates_and_quarantines_conflicts(tmp_path):
    h=GoalHistory(tmp_path/'history.json')
    raw={'statusName':'Finished','homeTeam':{'name':'Home'},'awayTeam':{'name':'Away'},
         'date':(NOW-timedelta(days=1)).isoformat(),'homeFTResult':1,'awayFTResult':2,'season':{'league':{'id':123}}}
    assert h.ingest('sstats',[raw,raw],NOW)==1
    assert len(h.data['results'])==1
    raw['homeFTResult']=3
    h.ingest('sstats',[raw],NOW)
    assert h.eligible('sstats:123',NOW)==[]
    assert next(iter(h.data['results'].values()))['conflict']
    assert GoalHistory(h.path).data==h.data


def test_fit_uses_opponents_and_excludes_future_results():
    rows=dataset()
    m=fit_model(rows,NOW)
    assert predict(m,'Team 0','Team 1')[0] > predict(m,'Team 1','Team 2')[0]
    future=result_row('League','Team 0','Team 1',NOW+timedelta(days=1),0,20,'test')
    assert fit_model(rows+[future],NOW)['beta']==m['beta']
    assert predict(m,'Missing','Team 1') is None
    assert over25(4)>over25(2)


def test_prospective_forecast_is_frozen_and_scored_only_after_result(tmp_path):
    history=GoalHistory(tmp_path/'history.json')
    for r in dataset():
        r['observed_at']=(NOW-timedelta(days=1)).isoformat()
        history.data['results'][r['id']]=r
    fixture=SimpleNamespace(home_team='Team 0',away_team='Team 1',league_name='League',commence_time=NOW+timedelta(hours=2))
    s=history.run_research([fixture],NOW)
    assert s['new_forecasts']==1 and s['resolved']==0
    first=next(iter(history.data['forecasts'].values())).copy()
    assert history.run_research([fixture],NOW+timedelta(minutes=10))['new_forecasts']==0
    assert next(iter(history.data['forecasts'].values()))==first
    r=result_row('League','Team 0','Team 1',fixture.commence_time,2,1,'test')
    r['observed_at']=(NOW+timedelta(hours=5)).isoformat()
    history.data['results'][r['id']]=r
    s=history.run_research([],NOW+timedelta(hours=5))
    assert s['resolved']==1 and s['brier'] is not None and s['baseline_brier'] is not None
    r['conflict']=True
    assert history.run_research([],NOW+timedelta(hours=6))['resolved']==0


def test_backtest_training_is_strictly_earlier(monkeypatch,tmp_path):
    from scripts import evaluate_goal_research as script
    history=GoalHistory(tmp_path/'history.json')
    for r in dataset():
        r['observed_at']=NOW.isoformat();history.data['results'][r['id']]=r
    original=script.fit_model
    def checked(rows,cutoff):
        from app.services.daily_match_registry import parse_time
        assert all(parse_time(r['kickoff']) < cutoff-timedelta(hours=3) for r in rows)
        return original(rows,cutoff)
    monkeypatch.setattr(script,'fit_model',checked)
    assert script.evaluate(history,10)['evaluated'] > 0


@pytest.mark.parametrize('side',['home','away'])
def test_daily_sstats_explicit_ft_and_null_do_not_fall_back(monkeypatch,side):
    from app.providers.sstats import SStatsContextProvider
    monkeypatch.setenv('PUBLICATION_PROFILE','daily_quality')
    row={side+'FTResult':1,side+'Result':4}
    assert SStatsContextProvider._extract_result(row,side)==1
    row[side+'FTResult']=None
    assert SStatsContextProvider._extract_result(row,side) is None
    assert SStatsContextProvider._extract_result({side+'Result':4,'statusName':'AfterExtraTime'},side) is None
    monkeypatch.delenv('PUBLICATION_PROFILE')
    assert SStatsContextProvider._extract_result(row,side)==4


def test_close_kickoff_duplicates_do_not_inflate_training(tmp_path):
    h=GoalHistory(tmp_path/'history.json')
    row={'statusName':'Finished','homeTeam':{'name':'Home'},'awayTeam':{'name':'Away'},
         'date':(NOW-timedelta(days=1)).isoformat(),'homeFTResult':1,'awayFTResult':2,'season':{'league':{'id':123}}}
    assert h.ingest('sstats',[row],NOW)==1
    row['date']=(NOW-timedelta(days=1)+timedelta(minutes=5)).isoformat()
    assert h.ingest('sstats',[row],NOW)==0
    assert len(h.data['results'])==1


def test_disconnected_opponents_are_not_comparable():
    rows=dataset()
    for i in range(36):
        rows.append(result_row('League','Other A','Other B',NOW-timedelta(days=i+1),2,0,'test'))
    model=fit_model(rows,NOW)
    assert predict(model,'Team 0','Other A') is None


def test_archive_failure_does_not_disable_provider(monkeypatch):
    import app.services.goal_research as module
    monkeypatch.setattr(module.GoalHistory,'ingest',lambda *args: (_ for _ in ()).throw(OSError('disk')))
    assert module.archive_results('sstats',[])=={'status':'error','error_type':'OSError'}


def test_research_old_alias_keys_keep_first_prediction_and_single_metric(tmp_path):
    from app.services.goal_research import VERSION
    h=GoalHistory(tmp_path/'history.json')
    kickoff=NOW-timedelta(days=2)
    base={'version':VERSION,'home':'Home','away':'Away','kickoff':kickoff.isoformat(),
          'created_at':(kickoff-timedelta(hours=2)).isoformat(),
          'status':'pending','p_over25':.2,'baseline_over25':.5}
    # Insertion order and best eventual score must not select the retained row.
    h.data['forecasts']={'alias-later':{**base,'created_at':(kickoff-timedelta(hours=1)).isoformat(),'p_over25':.9},
                         'first':base.copy()}
    r=result_row('League','Home','Away',kickoff,2,1,'test')
    # Result normalizer lowercases the names just as actual stored forecasts do.
    for f in h.data['forecasts'].values():f.update(home=r['home'],away=r['away'])
    r['observed_at']=(kickoff+timedelta(hours=3)).isoformat()
    h.data['results'][r['id']]=r
    s=h.run_research([],NOW)
    assert s['resolved']==1 and s['duplicates_ignored']==1
    assert s['brier']==pytest.approx(.64)
    assert h.data['forecasts']['alias-later']['duplicate_of']=='first'
    assert len(GoalHistory(h.path).data['forecasts'])==2


def test_new_fixture_aliases_do_not_create_second_research_prediction(tmp_path,monkeypatch):
    import app.services.goal_research as module
    h=GoalHistory(tmp_path/'history.json')
    monkeypatch.setattr(module,'fit_model',lambda *args:object())
    monkeypatch.setattr(module,'predict',lambda *args:(1.2,1.4))
    monkeypatch.setattr(module,'resolve_team',lambda model,name:'home' if 'Home' in name else 'away')
    # Model dictionary is only used for the fixed league baseline here.
    monkeypatch.setattr(module,'fit_model',lambda *args:{'league_total':2.5,'count':40,'counts':{'home':8,'away':8}})
    m=SimpleNamespace(home_team='Home FC',away_team='Away FC',league_name='League',commence_time=NOW+timedelta(hours=2))
    alias=SimpleNamespace(**{**vars(m),'home_team':'Home Football Club'})
    assert h.run_research([m,alias],NOW)['new_forecasts']==1
    assert h.run_research([alias],NOW+timedelta(minutes=10))['new_forecasts']==0


def test_pending_research_warns_on_missing_results_without_inventing_score(tmp_path):
    from app.services.goal_research import VERSION
    h=GoalHistory(tmp_path/'history.json')
    h.data['forecasts']={'old':{'version':VERSION,'home':'home','away':'away',
       'kickoff':(NOW-timedelta(hours=10)).isoformat(),'created_at':(NOW-timedelta(hours=12)).isoformat(),
       'status':'pending','p_over25':.5,'baseline_over25':.5}}
    s=h.run_research([],NOW)
    assert s['overdue_results']==1 and s['oldest_overdue_hours']==10
    assert s['resolved']==0 and s['brier'] is None
    assert 'total' not in h.data['forecasts']['old']


def recovery_forecast(kickoff=None):
    kickoff=kickoff or NOW-timedelta(days=2)
    return {'version':'opponent-poisson-research-v1','home':'home','away':'away','kickoff':kickoff.isoformat(),
            'created_at':(kickoff-timedelta(hours=2)).isoformat(),'status':'pending',
            'p_over25':.5,'baseline_over25':.5}


def install_recovery_client(monkeypatch,responder):
    from app.services import research_result_recovery as recovery
    calls=[]
    class Response:
        status_code=200
        def __init__(self,payload):self.payload=payload
        def raise_for_status(self):pass
        def json(self):return self.payload
    class Client:
        def __init__(self,**kwargs):pass
        async def __aenter__(self):return self
        async def __aexit__(self,*args):pass
        async def get(self,url,**kwargs):
            calls.append((url,kwargs));return Response(responder(url,kwargs))
    monkeypatch.setattr(recovery,'BudgetedAsyncClient',Client)
    return calls


def test_football_data_recovers_result_without_sstats_key(tmp_path,monkeypatch):
    import asyncio
    h=GoalHistory(tmp_path/'history.json');f=recovery_forecast();h.data['forecasts']['f']=f
    def responder(url,kwargs):
        assert kwargs['params']['dateTo']=='2026-10-17'
        return {'matches':[{'id':42,'status':'FINISHED','utcDate':f['kickoff'],
                'homeTeam':{'name':'Home'},'awayTeam':{'name':'Away'},'competition':{'code':'PL'},
                'score':{'duration':'REGULAR','fullTime':{'home':1,'away':2}}}]}
    calls=install_recovery_client(monkeypatch,responder)
    s=asyncio.run(h.refresh_overdue_results(SimpleNamespace(football_data_api_key='fake'),NOW))
    assert s['alternative']['added']==1 and len(calls)==1
    assert h.run_research([],NOW)['resolved']==1
    assert h.data['forecasts']['f']['total']==3
    assert asyncio.run(h.refresh_overdue_results(SimpleNamespace(football_data_api_key='fake'),NOW))['alternative']['requests']==0


@pytest.mark.parametrize('configured,expected', [(None,3), ('12',12), ('99',12), ('0',0)])
def test_addressed_recovery_limits_requests_and_checks_returned_identity(tmp_path,monkeypatch,configured,expected):
    if configured is not None:
        monkeypatch.setenv('DAILY_RESULT_DETAIL_REQUESTS_PER_RUN', configured)
    import asyncio
    from app.services.research_result_recovery import recover_alternative_results
    h=GoalHistory(tmp_path/'history.json')
    for i in range(1,16):
        f=recovery_forecast(NOW-timedelta(days=i));f.update(source_ids={'sstats':str(i)},competition_name='Germany - Bundesliga');h.data['forecasts'][str(i)]=f
    def responder(url,kwargs):
        if '/Games/' in url:
            # The endpoint returns an unrelated game with the requested ID.
            return {'data':{'id':int(url.rsplit('/',1)[1]),'statusName':'Finished',
                'date':h.data['forecasts']['1']['kickoff'],'homeTeam':{'name':'Other'},'awayTeam':{'name':'Away'},
                'homeFTResult':1,'awayFTResult':0,'season':{'league':{'id':1}}}}
        return {'matches':[]} if 'football-data' in url else []
    calls=install_recovery_client(monkeypatch,responder)
    s=asyncio.run(recover_alternative_results(h,SimpleNamespace(sstats_api_key='fake',football_data_api_key='fake'),NOW))
    assert len(calls)==s['requests']==expected+3
    assert s['added']==0 and h.data['results']=={}
    assert sum('/Games/' in url for url,_ in calls)==expected
    assert sum('football-data' in url for url,_ in calls)==2
    assert sum('openligadb' in url for url,_ in calls)==1
    assert all(f['status']=='pending' for f in h.data['forecasts'].values())


def test_recovery_never_uses_et_or_wrong_squad_result():
    from app.services.research_result_recovery import relevant_rows
    f=recovery_forecast()
    row={'matchIsFinished':True,'leagueName':'Cup','matchDateTimeUTC':f['kickoff'],
         'team1':{'teamName':'Home'},'team2':{'teamName':'Away'},
         'matchResults':[{'resultTypeKind':'AfterExtraTime','pointsTeam1':3,'pointsTeam2':2}]}
    assert relevant_rows('openligadb',[row],[f])==[]
    row['matchResults']=[{'resultTypeKind':'After90Minutes','pointsTeam1':1,'pointsTeam2':1}]
    assert len(relevant_rows('openligadb',[row],[f]))==1
    row['team1']['teamName']='Home U19'
    assert relevant_rows('openligadb',[row],[f])==[]


def test_legacy_provider_binding_requires_unique_exact_fixture(tmp_path):
    from app.services.research_result_recovery import bind_source_ids
    h=GoalHistory(tmp_path/'history.json');f=recovery_forecast()
    row={k:f[k] for k in ('home','away','kickoff')}
    h.data['fixture_ids']={'sstats:1':row,'sstats:2':row}
    bind_source_ids(h,[f]);assert not f.get('source_ids')
    del h.data['fixture_ids']['sstats:2']
    bind_source_ids(h,[f]);assert f['source_ids']=={'sstats':'1'}


def test_complete_empty_date_backfill_slows_down(tmp_path,monkeypatch):
    import asyncio
    from app.services.settlement import SettlementService
    h=GoalHistory(tmp_path/'history.json');f=recovery_forecast();h.data['forecasts']['f']=f;calls=[]
    async def fetch(service,*args,**kwargs):
        calls.append(1);service.sstats_fetch_stats={'requests':1,'complete':True};return []
    monkeypatch.setattr(SettlementService,'_fetch_sstats_rows',fetch)
    install_recovery_client(monkeypatch,lambda *_:{})
    settings=SimpleNamespace(sstats_api_key='fake')
    asyncio.run(h.refresh_overdue_results(settings,NOW))
    asyncio.run(h.refresh_overdue_results(settings,NOW+timedelta(hours=6)))
    assert len(calls)==1
    asyncio.run(h.refresh_overdue_results(settings,NOW+timedelta(hours=12)))
    assert len(calls)==2
    asyncio.run(h.refresh_overdue_results(settings,NOW+timedelta(hours=30)))
    assert len(calls)==2
    asyncio.run(h.refresh_overdue_results(settings,NOW+timedelta(hours=36)))
    assert len(calls)==3


def test_recovery_auth_failure_stops_provider_and_redacts_diagnostics(tmp_path,monkeypatch):
    import asyncio,json
    from app.services import research_result_recovery as recovery
    h=GoalHistory(tmp_path/'history.json')
    for i in (1,2,3):h.data['forecasts'][str(i)]=recovery_forecast(NOW-timedelta(days=i))
    calls=[]
    class Response:
        status_code=401
        def raise_for_status(self):raise RuntimeError('secret-token-must-not-appear')
    class Client:
        def __init__(self,**kw):pass
        async def __aenter__(self):return self
        async def __aexit__(self,*args):pass
        async def get(self,*args,**kw):calls.append(1);return Response()
    monkeypatch.setattr(recovery,'BudgetedAsyncClient',Client)
    s=asyncio.run(recovery.recover_alternative_results(h,SimpleNamespace(football_data_api_key='secret-token-must-not-appear'),NOW))
    assert len(calls)==1 and s['checks'][0]['http_status']==401
    assert 'secret-token' not in json.dumps(s) and 'secret-token' not in h.path.read_text()
    assert asyncio.run(recovery.recover_alternative_results(h,SimpleNamespace(football_data_api_key='fake'),NOW+timedelta(hours=6)))['requests']==1


def test_alternative_score_cannot_clear_quarantined_result(tmp_path,monkeypatch):
    import asyncio
    from app.services.research_result_recovery import recover_alternative_results
    h=GoalHistory(tmp_path/'history.json');f=recovery_forecast();h.data['forecasts']['f']=f
    r=result_row('League','Home','Away',f['kickoff'],1,0,'sstats');r.update(conflict=True,observed_at=NOW.isoformat());h.data['results'][r['id']]=r
    install_recovery_client(monkeypatch,lambda *_:{'matches':[{'id':42,'status':'FINISHED','utcDate':f['kickoff'],
        'homeTeam':{'name':'Home'},'awayTeam':{'name':'Away'},'competition':{'code':'League'},
        'score':{'duration':'REGULAR','fullTime':{'home':1,'away':0}}}]})
    asyncio.run(recover_alternative_results(h,SimpleNamespace(football_data_api_key='fake'),NOW))
    assert h.run_research([],NOW)['resolved']==0
    assert r['conflict'] and f['resolution_reason']=='conflicting_result'


@pytest.mark.parametrize('nested,finished',[(True,True),(False,True),(True,False)])
def test_sstats_detail_game_wrapper_and_postponed_status(tmp_path,monkeypatch,nested,finished):
    import asyncio
    from app.services.research_result_recovery import recover_alternative_results
    h=GoalHistory(tmp_path/'history.json');f=recovery_forecast();f['source_ids']={'sstats':'42'};h.data['forecasts']['f']=f
    h.data['result_endpoint_checks']={'sstats:42':{'at':NOW.isoformat(),'status':'checked'}}
    row={'id':42,'date':f['kickoff'],'statusName':'Finished' if finished else 'Postponed',
         'homeTeam':{'name':'Home'},'awayTeam':{'name':'Away'},'season':{'league':{'id':1}},
         'homeFTResult':2 if finished else None,'awayFTResult':1 if finished else None}
    install_recovery_client(monkeypatch,lambda *_:{'data':{'game':row,'statistics':{}} if nested else row})
    result=asyncio.run(recover_alternative_results(h,SimpleNamespace(sstats_api_key='fake'),NOW))
    assert result['requests']==1 and result['added']==int(finished)
    assert result['checks'][0]['game_status']==row['statusName']
    assert 'response_issue' not in result['checks'][0]
    receipt = result['checks'][0]['detail_statistics_evidence']
    assert receipt['exact_requested_game_id'] is True
    assert receipt['statistics_shape'] == ('object' if nested else 'no_game_wrapper')
    assert receipt['finished_regulation_row'] is finished
    assert receipt['existing_result_identity_admitted'] is finished
    identity = result['checks'][0]['detail_identity_evidence']
    assert identity['target_rows'] == 1
    assert identity['raw_event']['matched_existing_rule'] == 1
    assert identity['normalized_final'] == (identity['raw_event'] if finished else None)
    if nested:
        assert set(receipt['field_pairs'].values()) == {'missing'}
    assert h.run_research([],NOW)['resolved']==int(finished)


@pytest.mark.parametrize("mismatch", ["kickoff", "home", "away", "nonfinal"])
def test_sstats_shot_fields_do_not_bypass_identity_or_final_status(tmp_path, monkeypatch, mismatch):
    import asyncio
    from app.services.research_result_recovery import recover_alternative_results

    h = GoalHistory(tmp_path / "history.json")
    f = recovery_forecast()
    f["source_ids"] = {"sstats": "42"}
    h.data["forecasts"]["f"] = f
    row = {
        "id": 42, "date": f["kickoff"], "statusName": "Finished",
        "homeTeam": {"name": "Home"}, "awayTeam": {"name": "Away"},
        "season": {"league": {"id": 1}}, "homeFTResult": 2, "awayFTResult": 1,
    }
    if mismatch == "kickoff":
        row["date"] = (datetime.fromisoformat(f["kickoff"]) + timedelta(hours=2)).isoformat()
    elif mismatch in ("home", "away"):
        row[mismatch + "Team"]["name"] = "Different Club"
    else:
        row["statusName"] = "Not Started"
    install_recovery_client(monkeypatch, lambda *_: {"data": {"game": row, "statistics": {
        "totalShotsHome": 5, "totalShotsAway": 6, "shotsOnGoalHome": 2, "shotsOnGoalAway": 1,
    }}})
    result = asyncio.run(recover_alternative_results(h, SimpleNamespace(sstats_api_key="fake"), NOW))
    assert result["requests"] == 1 and result["added"] == 0
    check = result["checks"][0]
    assert check["detail_statistics_evidence"]["field_pairs"]["totalShots"] == "paired_numeric_nonzero"
    assert check["detail_statistics_evidence"]["existing_result_identity_admitted"] is False
    identity = check["detail_identity_evidence"]
    raw = identity["raw_event"]
    if mismatch == "nonfinal":
        assert raw["matched_existing_rule"] == 1 and identity["normalized_final"] is None
        assert f["provider_result_status"] == "Not Started"
    else:
        assert raw["matched_existing_rule"] == 0
        assert identity["normalized_final"]["matched_existing_rule"] == 0
        key = "kickoff_outside_15_minutes" if mismatch == "kickoff" else mismatch + "_identity_mismatch"
        assert raw[key] == identity["normalized_final"][key] == 1
        assert "provider_result_status" not in f
    assert h.data["results"] == {} and f["status"] == "pending"


def test_comparison_is_frozen_and_uses_paired_fixture_population(tmp_path):
    from app.services.goal_comparison import variants, summarize, PROTOCOL
    model=fit_model(dataset(),NOW)
    values=variants(model,'Team 0','Team 1')
    assert set(values)=={'league','opponent_poisson','shrunk_poisson'}
    assert all(0 < row['p'] < 1 for row in values.values())
    base=values['opponent_poisson']['expected_total'];prior=values['league']['expected_total']
    assert min(base,prior)<=values['shrunk_poisson']['expected_total']<=max(base,prior)
    rows=[{'comparison':{'protocol':PROTOCOL,'models':values},'status':'resolved','total':4},
          {'comparison':{'protocol':PROTOCOL,'models':values},'status':'pending'},
          {'status':'resolved','total':0}]
    s=summarize(rows)
    assert s['tracked']==2 and s['settled']==1
    assert all(x['count']==1 for x in s['models'].values())
    assert not s['automatic_live_promotion']


def test_comparison_walk_forward_keeps_test_after_validation(tmp_path,monkeypatch):
    from scripts import evaluate_goal_research as script
    h=GoalHistory(tmp_path/'history.json')
    for r in dataset():
        r['observed_at']=(__import__('datetime').datetime.fromisoformat(r['kickoff'])+timedelta(hours=3)).isoformat()
        h.data['results'][r['id']]=r
    original=script.fit_model
    def fit(rows,cutoff):
        assert all(__import__('datetime').datetime.fromisoformat(r['kickoff'])<cutoff-timedelta(hours=3) for r in rows)
        return original(rows,cutoff)
    monkeypatch.setattr(script,'fit_model',fit)
    result=script.evaluate_comparison(h,30)
    assert result['validation']['league']['count']>0 and result['test']['league']['count']>0
    assert result['selected_on_validation']==min(result['validation'],key=lambda name:result['validation'][name]['brier'])
    assert len({row['count'] for row in result['test'].values()})==1


@pytest.mark.parametrize('status',['Finished After Penalty','Finished After Penalties','Finished After Extra Time'])
def test_sstats_finished_extended_status_requires_regulation_score(status):
    row={'id':1,'statusName':status,'date':NOW.isoformat(),'homeTeam':{'name':'Home'},'awayTeam':{'name':'Away'},
         'season':{'league':{'id':1}},'homeFTResult':1,'awayFTResult':1,'homeResult':5,'awayResult':4}
    r=normalize_result('sstats',row)
    assert (r['hg'],r['ag'])==(1,1)
    row['homeFTResult']=None
    assert normalize_result('sstats',row) is None


def test_recent_filtered_result_gets_one_existing_sstats_slot(tmp_path, monkeypatch):
    import asyncio

    from app.services.research_result_recovery import recover_alternative_results

    monkeypatch.setenv("DAILY_RESULT_DETAIL_REQUESTS_PER_RUN", "2")
    history = GoalHistory(tmp_path / "history.json")
    recent = recovery_forecast(NOW - timedelta(hours=4))
    recent.update(id="chosen", source_ids={"sstats": "90"})
    history.data["priced_totals_trials"] = [recent]
    history.data["totals_loss_review"] = {
        "decisions": {"chosen": {**recent, "pick": {"reason": "selected"}}}
    }
    for index in (1, 2):
        old = recovery_forecast(NOW - timedelta(days=index))
        old["source_ids"] = {"sstats": str(index)}
        history.data["forecasts"][str(index)] = old
    calls = install_recovery_client(monkeypatch, lambda url, kwargs: {})
    result = asyncio.run(recover_alternative_results(
        history, SimpleNamespace(sstats_api_key="fake", enable_openligadb_context=False), NOW,
    ))
    assert result["requests"] == 2 and result["priority_sstats_targets"] == 1
    assert [url.rsplit("/", 1)[1] for url, _ in calls] == ["90", "1"]
    assert result["added"] == 0
    assert recent["status"] == "pending"


def _archived_sstats_result(history, forecast, kickoff, sid="42"):
    result = result_row("sstats:1", forecast["home"], forecast["away"], kickoff.isoformat(), 2, 1, "sstats", sid)
    result["observed_at"] = (kickoff + timedelta(hours=3)).isoformat()
    history.data["results"][result["id"]] = result
    history.data["fixture_ids"]["sstats:" + sid] = {
        "league": "sstats:1",
        "home": result["home"],
        "away": result["away"],
        "kickoff": result["kickoff"],
    }
    return result


def test_archived_other_kickoff_skips_only_same_provider_detail(tmp_path, monkeypatch):
    import asyncio
    import copy

    from app.services.research_result_recovery import recover_alternative_results

    monkeypatch.setenv("DAILY_RESULT_DETAIL_REQUESTS_PER_RUN", "3")
    history = GoalHistory(tmp_path / "history.json")
    original = recovery_forecast(NOW - timedelta(days=4))
    original["source_ids"] = {"sstats": "42"}
    history.data["forecasts"]["old"] = original
    _archived_sstats_result(history, original, NOW - timedelta(days=3))
    before = copy.deepcopy(original)
    other = recovery_forecast(NOW - timedelta(days=2))
    other["source_ids"] = {"sstats": "43"}
    history.data["forecasts"]["other"] = other

    calls = install_recovery_client(monkeypatch, lambda *_: {"matches": []})
    summary = asyncio.run(recover_alternative_results(
        history, SimpleNamespace(sstats_api_key="fake", football_data_api_key="fake", enable_openligadb_context=False), NOW,
    ))
    assert summary["sstats_detail_archived_other_kickoff_rows"] == 1
    assert summary["sstats_detail_archived_other_kickoff_ids_skipped"] == 1
    assert [url for url, _ in calls if "/Games/" in url] == ["https://api.sstats.net/Games/43"]
    assert any("football-data" in url and kwargs["params"]["dateFrom"] == original["kickoff"][:10] for url, kwargs in calls)
    assert original == before
    assert history.run_research([], NOW)["resolved"] == 0
    assert original["status"] == "pending" and "total" not in original


@pytest.mark.parametrize("reason", ["different_team", "conflict", "two_results", "binding_mismatch", "unobserved", "future_observation"])
def test_archived_kickoff_filter_does_not_skip_unverified_identity(tmp_path, reason):
    from app.services.research_result_recovery import archived_sstats_kickoff_mismatches

    history = GoalHistory(tmp_path / "history.json")
    original = recovery_forecast(NOW - timedelta(days=4))
    original["source_ids"] = {"sstats": "42"}
    result = _archived_sstats_result(history, original, NOW - timedelta(days=3))
    if reason == "different_team":
        original["home"] = "home u19"
    elif reason == "conflict":
        result["conflict"] = True
    elif reason == "two_results":
        history.data["results"]["duplicate"] = {**result, "id": "duplicate"}
    elif reason == "binding_mismatch":
        history.data["fixture_ids"]["sstats:42"]["kickoff"] = original["kickoff"]
    elif reason == "unobserved":
        result.pop("observed_at")
    elif reason == "future_observation":
        result["observed_at"] = (NOW + timedelta(hours=1)).isoformat()
    assert archived_sstats_kickoff_mismatches(history, {"42": [original]}, NOW) == {}


def test_current_kickoff_remains_eligible_when_old_forecast_has_same_id(tmp_path, monkeypatch):
    import asyncio

    from app.services.research_result_recovery import recover_alternative_results

    h = GoalHistory(tmp_path / "history.json")
    older = recovery_forecast(NOW - timedelta(days=4))
    current = recovery_forecast(NOW - timedelta(days=3))
    older["source_ids"] = current["source_ids"] = {"sstats": "42"}
    h.data["forecasts"] = {"old": older, "current": current}
    _archived_sstats_result(h, older, NOW - timedelta(days=3))
    calls = install_recovery_client(monkeypatch, lambda *_: {})
    summary = asyncio.run(recover_alternative_results(h, SimpleNamespace(sstats_api_key="fake", enable_openligadb_context=False), NOW))
    assert summary["sstats_detail_archived_other_kickoff_rows"] == 1
    assert summary["sstats_detail_archived_other_kickoff_ids_skipped"] == 0
    assert len(calls) == 1 and calls[0][0].endswith("/42")
    assert older["status"] == current["status"] == "pending"


def test_archived_kickoff_filter_skips_literal_display_spelling_only(tmp_path, monkeypatch):
    import asyncio
    import copy

    from app.services.research_result_recovery import recover_alternative_results

    history = GoalHistory(tmp_path / "history.json")
    original = recovery_forecast(NOW - timedelta(days=4))
    original.update(home="AmaZulu FC", away="Kruger United", source_ids={"sstats": "42"})
    history.data["priced_totals_trials"] = [original]
    archived = _archived_sstats_result(history, original, NOW - timedelta(days=3))
    assert archived["home"] == "amazulu" and archived["away"] == "kruger united"
    before = copy.deepcopy(original)

    other = recovery_forecast(NOW - timedelta(days=2))
    other["source_ids"] = {"sstats": "43"}
    history.data["forecasts"]["other"] = other
    calls = install_recovery_client(monkeypatch, lambda *_: {"matches": []})
    summary = asyncio.run(recover_alternative_results(
        history, SimpleNamespace(sstats_api_key="fake", football_data_api_key="fake",
                                 enable_openligadb_context=False), NOW,
    ))
    assert summary["sstats_detail_archived_other_kickoff_rows"] == 1
    assert summary["sstats_detail_archived_other_kickoff_ids_skipped"] == 1
    assert [url for url, _ in calls if "/Games/" in url] == ["https://api.sstats.net/Games/43"]
    assert any("football-data" in url and kwargs["params"]["dateFrom"] == original["kickoff"][:10]
               for url, kwargs in calls)
    assert original == before
    assert summary["added"] == 0


@pytest.mark.parametrize(("home", "away"), [
    ("AmaZulu U19 FC", "Kruger United"),
    ("AmaZulu Reserves FC", "Kruger United"),
    ("AmaZulu Women FC", "Kruger United"),
    ("AmaZulu AFC", "Kruger United"),
    ("AmaZulu", "Kruger"),  # never a token subset
    ("Kruger United", "AmaZulu FC"),  # never swapped sides
    ("AmaZulu City FC", "Kruger United"),
])
def test_archived_kickoff_display_match_does_not_expand_team_identity(tmp_path, home, away):
    from app.services.research_result_recovery import archived_sstats_kickoff_mismatches

    history = GoalHistory(tmp_path / "history.json")
    original = recovery_forecast(NOW - timedelta(days=4))
    original.update(home="AmaZulu FC", away="Kruger United", source_ids={"sstats": "42"})
    _archived_sstats_result(history, original, NOW - timedelta(days=3))
    original.update(home=home, away=away)
    assert archived_sstats_kickoff_mismatches(history, {"42": [original]}, NOW) == {}


def test_reviewed_result_scope_diagnostic_cannot_admit_name_mismatch(tmp_path, monkeypatch):
    import asyncio
    from app.services.research_result_recovery import recover_alternative_results
    kickoff = datetime(2027, 1, 1, 12, 30, tzinfo=UTC)
    now = kickoff + timedelta(hours=9)
    h = GoalHistory(tmp_path / "history.json")
    f = recovery_forecast(kickoff)
    f.update(home="millwall", away="wolverhampton wanderers", source_ids={"sstats": "1563376"},
             competition_name="England - Championship")
    h.data["forecasts"]["f"] = f
    country = {"code": "GB-ENG"}
    row = {"id": 1563376, "date": f["kickoff"], "statusName": "Finished",
           "homeTeam": {"name": "Millwall", "id": 58, "country": country},
           "awayTeam": {"name": "Wolves", "id": 39, "country": country},
           "season": {"league": {"id": 40, "name": "Championship", "country": country}},
           "homeFTResult": 2, "awayFTResult": 1}
    calls = install_recovery_client(monkeypatch, lambda *_: {"data": {"game": row, "statistics": {}}})
    result = asyncio.run(recover_alternative_results(h, SimpleNamespace(sstats_api_key="fake"), now))
    assert result["requests"] == 1 and result["added"] == 0
    check = result["checks"][0]
    assert check["detail_statistics_evidence"]["existing_result_identity_admitted"] is False
    assert check["reviewed_result_scope_evidence"]["normalized_final_rows_matching_review"] == 1
    assert h.data["results"] == {} and f["status"] == "pending"
    assert "provider_result_status" not in f
