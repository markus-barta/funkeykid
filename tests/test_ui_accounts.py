"""Exercise the Alpine component with controlled delivery order, without providers."""
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.fixture
def component():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is needed to exercise the editor queue")
    html = (Path(__file__).parents[1] / "static/index.html").read_text()
    script = html[html.index("const FK_I ="):].split("</script>", 1)[0]
    setup = """
    const assert=require('node:assert/strict');
    const vm=funkeykid();
    let serial=0;
    vm._newId=()=>String(++serial);
    function snapshot(rev,active='A',generation=1) {
      return {rev,doc_rev:10,boot_id:'server',providers:{elevenlabs:{active,accounts:[{id:active,generation}]}}};
    }
    vm.acc=snapshot(1);
    """
    def run(body):
        code = ("globalThis.crypto ||= require('node:crypto').webcrypto;\n" + script + setup + "(async()=>{" + body +
                "})().then(()=>console.log('completed')).catch(err=>{console.error(err);process.exitCode=1})")
        result = subprocess.run([node, "-"], input=code, stdout=subprocess.PIPE, text=True, check=True, timeout=10)
        assert result.stdout.strip() == "completed", "Component did not finish"
    return run


def test_component_rejects_an_unsettled_promise(component):
    with pytest.raises(AssertionError, match="Component did not finish"):
        component("await new Promise(()=>{}); assert.fail()")


def test_local_refusal_keeps_unresolved_generation_id(component):
    component("""
    let run, allowed=true;
    const ops=[], e={id:'a',word:'Apfel'};
    vm.ed={setId:'s',L:'A'};
    vm._edFlushText=vm.loadJobs=()=>{};
    vm._edEnqueue=job=>run=job.run;
    vm._call=async(url,o)=>{ops.push(o.json.op);return {ok:false,d:{},answered:false,error:'offline'}};
    vm.canDo=()=>allowed;
    vm.accReadiness=()=>({text:'Kein Guthaben'});
    vm.edGen(e,'IMG'); await run();
    vm.edGen(e,'IMG'); allowed=false; await run();
    assert.equal(ops.length,1);
    allowed=true; vm.edGen(e,'IMG'); await run();
    assert.deepEqual(ops,['1','1']);
    """)


@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize("change", ["generation", "name", "gone", "boot"])
def test_sheet_invalidated_on_target_change(component, saved, change):
    component("""
    let notice;
    vm.accSheet={id:'A',generation:1,boot:'server',saved:%s};
    vm.accClose=()=>vm.accSheet=null;
    vm.showToast=text=>notice=text;
    const next=snapshot(2);
    vm._call=async()=>({ok:true,d:next});
    await vm.accRequest();
    assert.ok(vm.accSheet);
    const changed=snapshot(3);
    const target=changed.providers.elevenlabs.accounts[0];
    switch ('%s') {
      case 'generation': target.generation++; break;
      case 'name': target.name='Neu'; break;
      case 'gone': changed.providers.elevenlabs.accounts=[]; break;
      case 'boot': changed.boot_id='restart'; break;
    }
    vm._call=async()=>({ok:true,d:changed});
    await vm.accRequest();
    assert.equal(vm.accSheet,null);
    assert.ok(notice);
    """ % ("{id:'A',generation:1}" if saved else "null", change))


@pytest.mark.parametrize("next_account", ["'B',1", "'A',2"])
def test_open_picker_discards_late_voice_and_stale_choice(component, next_account):
    component("""
    const old={voice_id:'old'}, fresh={voice_id:'new'};
    let resolve, reads=0;
    vm.vp={source:'mine',code:'de',seq:0,voices:[old],binding:vm.vpBinding()};
    vm._voicePatch=()=>assert.fail('stale choice');
    vm._call=async url=>{
      if(url.includes('ai-accounts')) return {ok:true,d:snapshot(2,%s)};
      if(++reads===1) return new Promise(r=>resolve=r);
      return {ok:true,d:{voices:[fresh],...vm.vpExpected()}};
    };
    const delayed=vm.vpLoad();
    await vm.accRequest();
    resolve({ok:true,d:{voices:[old]}});
    await delayed;
    assert.equal(reads,2);
    assert.deepEqual(vm.vp.voices,[fresh]);
    await vm.vpChoose(old);
    """ % next_account)


def test_lookup_never_posts_and_detached_receipt_is_displayed(component):
    component("""
    const a={id:'A',name:'Alt'}, receipt={receipt_id:'opaque',at:10,steps:[],cost:{}};
    vm.accPending.A={op:'lost',name:a.name,boot:'server',generation:1};
    vm._call=async (url,options)=>{
      assert.equal(url,'/api/ai-accounts/A/receipts/lost');
      assert.equal(options.method,undefined);
      return {status:404,d:{error_code:'not_found'}};
    };
    await vm.accTest(a);
    assert.ok(vm.accMissing.A && !vm.accPending.A);
    vm.accWrite=async()=>({status:409,answered:true,d:{receipt}});
    await vm.accTest(a);
    assert.equal(vm.accLast.receipt_id,'opaque');
    assert.ok(!vm.accMissing.A);
    assert.equal(vm.accCount(30,true,true),'≤ ≈ 30');
    """)


def test_announced_revision_rejects_late_mutation_and_retries_failed_reads(component):
    component("""
    let timer,reads=0;
    global.setTimeout=fn=>{timer=fn;return 1};
    vm.accNewest=3;
    vm._call=async url=>{
      if(url.endsWith('/activate'))return {ok:true,d:snapshot(2,'B')};
      if(!reads++)return {ok:false,error:'offline'};
      return {ok:true,d:snapshot(3)};
    };
    const response=await vm.accWrite('/B/activate');
    assert.ok(response.superseded);
    assert.equal(vm.acc.rev,1);
    timer(); await vm.accQ;
    assert.equal(vm.acc.rev,1);
    assert.ok(vm.accBehind());
    timer(); await vm.accQ;
    assert.equal(vm.acc.rev,3);
    assert.equal(vm.accActive('elevenlabs').id,'A');
    assert.equal(reads,2);
    """)


@pytest.mark.parametrize("mismatch", ["account_id:'B'", "boot_id:'old'", "generation:3"])
def test_picker_rejects_unseen_intermediate_account(component, mismatch):
    component("""
    const wrong={voice_id:'private'}, fresh={voice_id:'current'};
    let reads=0;
    vm.vp={source:'mine',code:'de',seq:0,voices:[]};
    vm._call=async url=>{
      assert.ok(!vm.vp.voices.includes(wrong));
      if(url.endsWith('ai-accounts'))return {ok:true,d:snapshot(3)};
      if(!reads++)return {ok:true,d:{...vm.vpExpected(),%s,voices:[wrong]}};
      return {ok:true,d:{...vm.vpExpected(),voices:[fresh]}};
    };
    await vm.vpLoad();
    assert.deepEqual(vm.vp.voices,[fresh]);
    assert.equal(reads,2);
    """ % mismatch)


def test_picker_patch_conflict_reloads_and_releases_selection(component):
    component("""
    const old={voice_id:'old'}, fresh={voice_id:'new'};
    vm.vp={source:'mine',code:'de',seq:0,voices:[old],binding:vm.vpBinding()};
    vm._loadVoiceLangsNow=vm.showToast=()=>{};
    vm._call=async (url,options)=>{
      if(url.endsWith('ai-accounts'))return {ok:true,d:snapshot(2)};
      if(url.includes('voice-languages')){
        for(const [k,v] of Object.entries(vm.vpExpected())) assert.equal(options.json[k],v);
        return {ok:false,status:409,answered:true,d:{error_code:'voice_binding'}};
      }
      return {ok:true,d:{...vm.vpExpected(),voices:[fresh]}};
    };
    await vm.vpChoose(old);
    assert.deepEqual(vm.vp.voices,[fresh]);
    assert.equal(vm.vp.choosing,false);
    """)


def test_picker_source_change_while_selection_is_saving(component):
    component("""
    const old={voice_id:'old'}, fresh={voice_id:'new'};
    vm.vp={source:'mine',code:'de',seq:0,voices:[old],binding:vm.vpBinding()};
    let finish;
    vm._voicePatch=()=>new Promise(resolve=>finish=resolve);
    vm._call=async()=>({ok:true,d:{...vm.vpExpected(),voices:[fresh]}});
    const saving=vm.vpChoose(old);
    await new Promise(resolve=>setImmediate(resolve));
    assert.ok(vm.vp.choosing);
    vm.vp.source='library'; vm.vp.search='';
    await vm.vpLoad();
    finish(true); await saving;
    assert.equal(vm.vp.choosing,false);
    assert.ok(vm.vpContains(fresh));
    """)


@pytest.mark.parametrize("change", ["receipt", "generation"])
def test_terminal_nonpaying_lookup_expires_with_new_evidence(component, change):
    component("""
    vm.accPending.A={op:'missing',name:'A',generation:1,boot:'server',previous:'old'};
    vm.accActive('elevenlabs').test={receipt_id:'old'};
    vm._call=async(url,options)=>{
      assert.equal(options.method,undefined);
      return {status:404,error:'Kein Test gelaufen, nichts berechnet.',d:{error_code:'not_run'}};
    };
    await vm.accLookup('A');
    assert.equal(vm.accMissing.A.op,'missing');
    assert.ok(!vm.accPending.A);
    const next=snapshot(2,'A',%s);
    next.providers.elevenlabs.accounts[0].test={receipt_id:'%s'};
    vm._call=async()=>({ok:true,d:next});
    await vm.accRequest();
    assert.ok(!vm.accMissing.A);
    """ % ((1, "new") if change == "receipt" else (2, "old")))


def test_account_reach_reloads_when_local_order_queue_settles(component):
    component("""
    let loads=0;
    vm.activeSetId='s'; vm.activeSet={track_order:[]};
    vm.loadAccounts=()=>loads++;
    vm._scheduleSetReload=vm._edOrderSoon=vm.statesFresh=()=>{};
    global.fetch=async()=>({ok:true,json:async()=>({ok:true})});
    await Promise.all([vm._saveTrackOrder(),vm._saveTrackOrder()]);
    assert.equal(loads,1);
    """)


def test_paid_audition_rechecks_queue_and_never_replays_conflict(component):
    component("""
    const voice={voice_id:'old',name:'Lea'}, sent=[];
    vm.vp={source:'mine',code:'de',seq:0,voices:[voice],binding:vm.vpBinding()};
    vm.vlangs.languages=[{code:'de',model:'eleven_v4'}];
    let dispatch, reconciled=0;
    vm._voiceSerial=job=>new Promise(resolve=>dispatch=()=>resolve(job()));
    vm._call=async(url,o)=>{
      sent.push(o.json);
      return {ok:false,d:{error_code:'voice_binding'},error:'Anderes Konto'};
    };
    vm.vpReconcile=async()=>{reconciled++};
    vm.showToast=()=>{};
    const first=vm.voiceTest('de',voice);
    vm.vp.voices=[];
    dispatch(); await first;
    assert.equal(sent.length,0);
    vm.vp.voices=[voice];
    const second=vm.voiceTest('de',voice);
    dispatch(); await second;
    assert.deepEqual(sent,[{lang:'de',model:'eleven_v4',voice_id:'old',voice_name:'Lea',...vm.vpExpected()}]);
    assert.equal(reconciled,1);
    assert.equal(vm.vtestBusy('de:old'),false);
    """)


def test_management_rejection_survives_revision_change(component):
    component("""
    const field={value:'CANARY-invalid'};
    const reason='Guthaben unbekannt. Der Schlüssel wurde nicht gespeichert.';
    vm.accSheet={p:'elevenlabs',id:'A',generation:1,docRev:10,boot:'server',management:true};
    vm._call=async(url,options)=>{
      if (options.method==='PUT') {
        assert.equal(field.value,'');
        return {ok:false,status:422,answered:true,error:reason,d:{error_code:'management'}};
      }
      return {ok:true,d:snapshot(2)};
    };
    vm.$nextTick=()=>{};
    global.document={querySelector:()=>field};
    await vm.accSubmit({querySelector:()=>field});
    assert.equal(vm.acc.rev,2);
    assert.equal(vm.accSheet.error,reason);
    assert.ok(!JSON.stringify(vm).includes('CANARY'));
    """)


def test_decline_removes_suggestion_even_after_balance_runs_out(component):
    component("""
    vm.ed={L:'A',blacklist:[]};
    vm.edSuggest={data:{word:'Auto'}};
    vm.acc.ready={suggest:{ok:false}};
    const calls=[];
    vm._edBlacklistOp=(letter,body)=>calls.push([letter,body]);
    vm._call=()=>assert.fail('no replacement request');
    vm.edRejectSuggest();
    assert.equal(vm.edSuggest,null);
    assert.deepEqual(vm.ed.blacklist,['Auto']);
    assert.deepEqual(calls,[['A',{add:'Auto'}]]);
    vm.edAcceptSuggest();
    """)


def test_progress_only_follows_initiating_test(component):
    component("""
    const a=vm.accActive('elevenlabs');
    vm.accWrite=async(path,body,method,quiet,rev,op)=>{
      assert.ok(body.progress_id && body.progress_id!==op);
      vm.accBusy='A/test';
      vm.accTestStep({id:'A',progress_id:body.progress_id,step:'sfx'});
      assert.match(vm.accStep,/Schritt 3/);
      const last=vm.accStep;
      vm.accTestStep({id:'A',progress_id:'other',step:'check'});
      vm.accTestStep({id:'B',progress_id:body.progress_id,step:'check'});
      vm.accTestStep({id:'A',step:'check'});
      assert.equal(vm.accStep,last);
      return {ok:false,answered:false,d:{}};
    };
    await vm.accTest(a);
    assert.equal(vm.accProgress,'');
    assert.equal(vm.accStep,'');
    """)


@pytest.mark.parametrize("concurrent", [False, True])
def test_management_confirmation_only_uses_own_measurement(component, concurrent):
    component('''
    const field={value:'CANARY'};
    vm.accSheet={p:'elevenlabs',id:'A',generation:1,docRev:10,boot:'server',management:true};
    vm.$nextTick=()=>{};
    vm.accClose=()=>vm.accSheet=null;
    vm.showToast=()=>{};
    let sends=0, asks=0;
    vm.ask=async()=>{asks++;return true};
    vm.accWrite=async(path,body,method,quiet,rev)=>{
      if (++sends===1) {
        vm.acc=snapshot(2,'A',%d);
        return {ok:false,status:409,d:{error_code:'needs_confirm'}};
      }
      assert.equal(rev,10);
      assert.equal(body.accept_unready,true);
      vm.acc=snapshot(3);
      return {ok:true,d:vm.acc};
    };
    await vm.accSubmit({querySelector:()=>field});
    assert.equal(field.value,'');
    assert.equal(asks,%d);
    assert.equal(sends,%d);
    ''' % ((2,0,1) if concurrent else (1,1,2)))


@pytest.mark.parametrize("conflict", ["stale", "superseded", "repeated"])
def test_free_refresh_reconciles_then_finishes_other_accounts(component, conflict):
    component("""
    const conflict='%s', posts=[], reads=[];
    let rev=2;
    function projection() {
      const current=snapshot(rev);
      current.providers={openrouter:{active:'R',accounts:[{id:'R',available:true,generation:1}]},...current.providers};
      current.providers.elevenlabs.accounts[0].available=true;
      return current;
    }
    vm._call=async(url,options)=>{
      if (!options.method) {
        reads.push(rev);
        return {ok:true,d:projection()};
      }
      assert.equal(options.method,'POST');
      assert.equal(options.json.rev,10);
      assert.ok(url.endsWith('/refresh'));
      const id=url.split('/').at(-2);
      posts.push(id);
      rev++;
      if (id==='R' && (posts.length===1 || conflict==='repeated')) {
        if (conflict==='superseded') {
          const old=projection();
          vm.accNewest=++rev;
          return {ok:true,d:old};
        }
        return {ok:false,status:409,d:{error_code:'stale'}};
      }
      return {ok:true,d:projection()};
    };
    assert.equal(await vm.loadAccounts(true),conflict!=='repeated');
    assert.deepEqual(posts,conflict==='superseded'?['R','A']:conflict==='stale'?['R','A','R']:['R','A','R','R']);
    assert.ok(reads.length>=2);
    assert.equal(vm.acc.rev,rev);
    assert.equal(vm.accBusy,'');
    """ % conflict)


def test_local_sidebar_switch_reloads_whole_word_estimate(component):
    component("""
    vm.tab='ailog';
    vm.activeSetId='s';
    vm.acc.reach={bundle:{voices:1}};
    vm._getSettings=async()=>({active_set:'dual'});
    vm._getJson=async url=>url==='/api/sets'?{s:{},dual:{}}:url==='/api/sets/dual'?{track_order:[]}: [];
    vm._setInstall=vm._mediaInstall=vm.loadQuiz=vm.loadKeymap=vm.loadOutdated=vm.statesFresh=vm.showToast=()=>{};
    global.fetch=async url=>{
      assert.equal(url,'/api/sets/dual/activate');
      return {ok:true,json:async()=>({ok:true})};
    };
    const calls=[];
    vm._call=async(url,opts)=>{
      calls.push([url,opts.method]);
      return {ok:true,d:{...snapshot(2),reach:{bundle:{voices:2}}}};
    };
    await vm.activateSet('dual');
    await vm.accQ;
    assert.equal(vm.activeSetId,'dual');
    assert.equal(vm.acc.reach.bundle.voices,2);
    assert.deepEqual(calls,[['/api/ai-accounts',undefined]]);
    """)


def test_measured_prices_are_positive_and_list_fallback_explains_zero_average(component):
    component("""
    const price=(kind,unit,sample=3,basis='ledger')=>vm.accBasis({kind,unit,sample,basis},true);
    assert.ok(price('suggest',.000023).includes('0,000023\u00a0USD'));
    assert.ok(price('sfx',.03).includes('0,03\u00a0Credits'));
    assert.ok(price('translate',1e-18).includes('1E-18'));
    assert.ok(price('image',.134,2,'list').includes('2 von 3 Messungen'));
    const zero=price('image',.134,4,'list');
    assert.ok(zero.includes('Listenpreis, geschätzt') && zero.includes('Durchschnitt aus 4 Messungen'));
    assert.ok(!zero.includes('von 3'));
    """)


@pytest.mark.parametrize("detached", [False, True])
def test_receipt_shown_on_card_never_returns_as_a_notice(component, detached):
    component('''
    const receipt={receipt_id:'mine',ok:true,at:1,steps:[],cost:{}};
    const normal=snapshot(2);
    normal.providers.elevenlabs.accounts[0].test=receipt;
    const newer=snapshot(3);
    newer.providers.elevenlabs.accounts[0].test={receipt_id:'other',ok:false};
    const responses=[normal,newer,snapshot(4,'A',2),snapshot(5,'B')];
    vm._call=async()=>({ok:true,d:responses.shift()});
    const detached=%s;
    if (!detached) await vm.accRequest();
    vm.accReceipt('A','Privat',receipt);
    assert.equal(!!vm.accLast,detached);
    assert.ok(vm.accOpen.A);
    while (responses.length) {
      await vm.accRequest();
      assert.equal(vm.accLast,null);
    }
    ''' % str(detached).lower())


def test_utc_month_change_reloads_reach_without_provider_checks(component):
    component('''
    const Clock=Date, reads=[];
    let now=Clock.parse('2026-12-30T23:59:59Z'), tick, costs=0;
    global.Date=class extends Clock { constructor(){super(now)} };
    global.setTimeout=(fn,ms)=>{tick=()=>{now+=ms;fn()}};
    vm._call=async (url,opts)=>{
      reads.push([url,opts.method]);
      return {ok:true,d:snapshot(2)};
    };
    vm.loadCosts=()=>costs++;
    vm._costsMidnight();
    tick(); await vm.accQ;
    assert.equal(costs,1);
    assert.deepEqual(reads,[]);
    tick(); await vm.accQ;
    assert.equal(new Date().toISOString(),'2027-01-01T00:00:02.000Z');
    assert.equal(costs,2);
    assert.deepEqual(reads,[['/api/ai-accounts',undefined]]);
    ''')


def test_bulk_voice_confirmation_separates_characters_and_current_credits(component):
    component('''
    const account=vm.accActive('elevenlabs');
    vm.fillMissingList=()=>['a'.repeat(28)];
    vm.fillAskApproved=()=>true;
    account.quota={remaining:17};
    const current=vm.fillAskLine();
    assert.ok(current.includes('28 Zeichen') && current.includes('17 Credits'));
    assert.ok(!current.includes('von 17'));
    account.stale=true;
    const stale=vm.fillAskLine();
    assert.ok(stale.includes('28 Zeichen') && !stale.includes('17'));
    account.stale=false;
    account.check_error='offline';
    assert.ok(!vm.fillAskLine().includes('17'));
    ''')


def test_management_action_for_denied_org_and_installed_keys(component):
    component("""
    const a={provider:'openrouter',identity:{kind:'org'},balance:{role:'inference',code:403}};
    assert.ok(vm.accCanManage(a));
    a.identity.kind='personal';
    assert.ok(!vm.accCanManage(a));
    a.identity.kind='org';
    for (const code of [401,500,undefined]) {
      a.balance.code=code;
      assert.ok(!vm.accCanManage(a));
    }
    a.identity.management_key=true;
    assert.ok(vm.accCanManage(a));
    """)


def test_key_sheet_keeps_opening_document_revision_until_conflict(component):
    component("""
    const field={value:'CANARY'};
    global.document={querySelector:()=>field};
    vm.$nextTick=()=>{};
    const a={id:'R',generation:1,identity:{management_key:false}};
    vm.acc.providers.openrouter={active:'R',accounts:[a]};
    vm.accForm('openrouter',a);
    vm.acc.doc_rev++;
    a.identity.management_key=true;
    vm.accWrite=async(path,body,method,quiet,rev)=>{
      assert.equal(rev,10);
      assert.equal(body.generation,1);
      return {ok:false,status:409,answered:true,error:'Geändert',d:{error_code:'stale'}};
    };
    await vm.accSubmit({querySelector:()=>field});
    assert.equal(vm.accSheet.error,'Geändert');
    assert.equal(vm.accSheet.docRev,11);
    assert.ok(vm.accSheet.detach);
    assert.equal(field.value,'');
    """)
