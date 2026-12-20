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
      return {rev,boot_id:'server',providers:{elevenlabs:{active,accounts:[{id:active,generation}]}}};
    }
    vm.acc=snapshot(1);
    """
    def run(body):
        subprocess.run([node, "-"], input="globalThis.crypto ||= require('node:crypto').webcrypto;\n" + script + setup + "(async()=>{" + body +
                       "})().catch(err=>{console.error(err);process.exitCode=1})",
                       text=True, check=True, timeout=10)
    return run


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
def test_sheet_invalidated_on_new_revision(component, saved):
    component("""
    let notice;
    vm.accSheet={id:'A',rev:1,boot:'server',saved:%s};
    vm.accClose=()=>vm.accSheet=null;
    vm.showToast=text=>notice=text;
    vm._call=async()=>({ok:true,d:snapshot(2,'A',2)});
    await vm.accRequest();
    assert.equal(vm.accSheet,null);
    assert.ok(notice);
    """ % ("{id:'A'}" if saved else "null"))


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
      return {ok:true,d:{voices:[fresh]}};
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
    vm.accPending.A={op:'lost',name:a.name};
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
