"""Replay the native HTTP adapter and installed guest against isolated transport."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

ORIGIN = "https://slack.com"
TOKEN = "fixture-slack-sentinel"
NATIVE = "integration.slack"
ITEM = {"cursor": "itr+1/=", "data": {"channel": "C123", "text": "Café & Co",
        "blocks": [{"type":"section","text":{"type":"mrkdwn","text":"*Hello* <@U123>"}}]}}
LIST = dict(operation="channels", query=[
    dict(name="types", value="public_channel,private_channel"),
    dict(name="limit", value="1"), dict(name="cursor", value="{{ $json.cursor }}")])
SEND = dict(operation="send", body="{{ $json.data }}")
BODY = {"ok": True, "channels": [{"id": "C123"}], "response_metadata": {"next_cursor": "next"}}
RECEIPT = {"ok": True, "channel": "C123", "ts": "123.456", "message": ITEM["data"]}
REVOKED = {"ok": False, "error": "token_revoked"}


def downstream(api, call, node, credential):
    flow = call("FlowService/CreateFlow", name="Slack downstream")["flow"]
    start, = flow["nodes"]
    output = dict(keepOnlySet=True, assignments=[
        dict(name="ok", value="{{ $json.body.ok }}"),
        dict(name="error", value="{{ $json.body.error }}")])
    flow.update(nodes=[start, dict(id="read", type=node, configJson=json.dumps(dict(LIST, credential=credential))),
                       dict(id="out", type="core.set", configJson=json.dumps(output))],
                edges=[{"from":start["id"], "to":"read"}, {"from":"read", "to":"out"}])
    run = call("RunService/StartRun", flowId=flow["id"], draft=flow, inputJson=json.dumps([ITEM]))["runId"]
    call("RunService/WatchRun", runId=run)
    result = call("RunService/GetNodeData", runId=run, nodeId="out", side="DATA_SIDE_OUTPUT")
    assert json.loads(result["itemsJson"]) == [REVOKED], result.get("error")


def check(api, args):
    calls = []
    mode = "list"

    def respond(method, path, headers, raw):
        calls.append((method, path, headers.get("Content-Type"), raw))
        assert headers["x-fixture-origin"] == ORIGIN
        if mode == "header":
            assert headers["X-Api-Key"] == TOKEN
        else:
            assert headers["Authorization"] == "Bearer " + TOKEN
        if mode in ["denied", "rate"]:
            return (403 if mode == "denied" else 429), {"error": TOKEN}
        if mode == "invalid":
            return 200, b"not-json"
        if mode in ["boundary","oversize"]:
            return 200, json.dumps(BODY).encode().ljust(10*1024*1024 + int(mode == "oversize"))
        if mode == "empty":
            return 204, b""
        if mode == "echo":
            return 200, {"token":TOKEN}, {"X-Echo":TOKEN}
        if mode == "revoked":
            return 200, REVOKED
        return 200, RECEIPT if method == "POST" else BODY, {"X-Request-Id":"fixture"}

    def account(call, origin=ORIGIN):
        return call("CredentialService/CreateCredential", name="Bearer "+origin, type="httpBearer",
                    fields=dict(origin=origin, token=TOKEN))["credential"]["id"]

    if args.migration:
        with api.tenant(respond) as call:
            rows = api.native_resume(call, NATIVE, dict(LIST, credential=account(call)), [ITEM])
            assert rows[0]["body"] == BODY
    with api.tenant(respond) as call:
        plugin = api.install(call, args.bundle, "wormation/plugin-slack" if args.marketplace else None)
        kind, = plugin["kinds"]
        activation = dict(package="slack", version=plugin["version"], installation=plugin["installation"],
                          enabled=True, hosts=["slack.com"], allowCredential=True, acknowledgeUnsigned=True)
        call("PluginService/SetPluginActivation", **activation)
        smoke = {"format":1, "variables":{}, "flows":[{
            "key":"ee843edf-373a-410d-911a-ae85b90bb6d7", "name":"Slack · list channels",
            "credentials":[{"type":"httpBearer","name":"Slack smoke account"}],
            "settings":{"tags":["node-smoke-test"]},
            "definition":{"edges":[{"from":"start","to":"read"}],"nodes":[
                {"id":"start","type":"trigger.start","position":{"x":0,"y":0},"config":{}},
                {"id":"read","type":kind,"position":{"x":270,"y":0},
                  "config":{"operation":"channels","credential":"rustmation:credential:0",
                            "query":[{"name":"limit","value":"1"}]}}
            ]}}]}
        if args.marketplace:
            assert json.loads(Path("smoke.json").read_text()) == smoke
        flow_id, = call("VersionService/ImportBundle",bundleJson=json.dumps(smoke))["flowIds"]
        credential = account(call)
        wrong = account(call, "https://other.invalid")
        header = call("CredentialService/CreateCredential", name="Header", type="httpHeader",
                      fields=dict(origin=ORIGIN, header="X-Api-Key",value=TOKEN))["credential"]["id"]
        print(kind, hashlib.sha256(args.bundle.read_bytes()).hexdigest(), flush=True)
        for mode, config, count, ok in [
            ("list",LIST,1,True), ("header",LIST,1,True),
            ("first",dict(operation="channels",body="{"),1,True),
            ("send",SEND,1,True), ("default",{},1,True),
            ("embedded",dict(SEND,body='{"channel":"{{ $json.data.channel }}","text":"Hi"}'),1,True),
            ("revoked",SEND,1,True),
            ("malformed",dict(SEND,body="{"),0,False), ("invalid",LIST,1,False),
            ("denied",LIST,1,False), ("rate",SEND,1,False), ("empty",LIST,1,True),
            ("wrong",LIST,0,False), ("echo",LIST,1,True),
            ("boundary",LIST,1,True), ("oversize",LIST,1,False), ("batch",LIST,16,True)
        ]:
            pair = []
            selected = {"header":header, "wrong":wrong}.get(mode, credential)
            for node in [NATIVE,kind]:
                calls.clear()
                result = api.run(call, node, dict(config,credential=selected), [ITEM]*(16 if mode=="batch" else 1))
                assert TOKEN not in json.dumps(result)
                assert len(calls)==count and result["status"]==("succeeded" if ok else "failed"), (
                    mode,node,len(calls),result.get("error"))
                rows = json.loads(result.get("itemsJson") or "[]")
                for row in rows:
                    row["headers"].pop("date",None)
                pair.append((calls.copy(),rows))
            assert pair[0]==pair[1],mode
            if mode=="send":
                assert calls[0][:2] == ("POST","/api/chat.postMessage")
                assert json.loads(calls[0][3])==ITEM["data"] and rows[0]["body"] == RECEIPT
            if mode=="default":
                assert json.loads(calls[0][3]) == {}
            if mode=="revoked":
                assert rows[0]["body"] == REVOKED
            if mode=="list":
                assert calls[0][:2] == ("GET","/api/conversations.list?types=public_channel%2Cprivate_channel&limit=1&cursor=itr%2B1%2F%3D")
                assert rows[0]["body"] == BODY
            print(mode,count,"requests per implementation",flush=True)
        mode = "revoked"
        for node in [NATIVE,kind]:
            downstream(api,call,node,credential)
        calls.clear()
        def withdraw():
            call("PluginService/SetPluginActivation",**dict(activation,allowCredential=False))
        result = api.resume_snapshot(call,kind,dict(SEND,credential=credential),[ITEM],before_resume=withdraw)
        assert result["status"]=="failed" and not calls and TOKEN not in json.dumps(result)
        call("PluginService/SetPluginActivation",**activation)
        if args.migration:
            for selected, base, replacement in [(credential,ORIGIN,header),(wrong,ORIGIN,wrong),
                                                  (credential,"https://other.invalid",credential)]:
                flow=call("FlowService/CreateFlow",name="Slack blocker")["flow"]
                start,=flow["nodes"]
                flow.update(nodes=[start,dict(id="step",type=NATIVE,
                    configJson=json.dumps(dict(LIST,credential=selected,baseUrl=base)))],
                    edges=[{"from":start["id"],"to":"step"}])
                saved=call("FlowService/SaveFlow",flow=flow,expectedDraftVersion=flow["draftVersion"])["flow"]
                preview=call("FlowService/ReviewPluginReplacement",flowId=saved["id"],nodeId="step",
                             draftVersion=saved["draftVersion"],credentialId=replacement)
                assert preview["blockers"] and not preview.get("review")
            for config, selected in [(LIST, credential),(SEND, header)]:
                api.migration(call,[(NATIVE,selected),(kind,selected)],config,activation)
            assert not calls
            api.check_second_version(call,args.bundle,activation,flow_id)
        other=call("TeamService/CreateTenant",name="Second",slug="second")["tenantId"]
        call("TeamService/SwitchTenant",tenantId=other)
        assert not call("PluginService/ListPlugins").get("plugins")
        try:
            api.run(call,kind,dict(SEND,credential=credential),[ITEM])
        except RuntimeError as err:
            assert TOKEN not in str(err)
        else:
            raise AssertionError("foreign Slack node unexpectedly admitted")
        assert not calls
        if args.export_smoke:
            args.export_smoke.write_text(json.dumps(smoke,ensure_ascii=False,indent=2)+"\n")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wormation",type=Path,default=Path("../../wormation"))
    parser.add_argument("--bundle",type=Path,default=Path("target/slack.wormation-plugin"))
    parser.add_argument("--export-smoke",type=Path)
    parser.add_argument("--migration",action="store_true")
    parser.add_argument("--marketplace",action="store_true")
    args=parser.parse_args()
    sys.path.insert(0,str(args.wormation.resolve()/"crates/plugin-host/fixtures"))
    import integration
    check(integration,args)
