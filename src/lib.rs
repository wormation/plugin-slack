use serde_json::{Value, json};
use std::cell::Cell;
use url::Url;
use wormation_plugin_sdk::guest_v3::{self as api, *};

const KIND: &str = "slack.messages";
const BASE: &str = "https://slack.com";
const LIMIT: u32 = 10 * 1024 * 1024;
const MAX_ITEMS: usize = 100_000;
const MAX_BYTES: usize = 16 * 1024 * 1024;

#[derive(Clone, Copy)]
struct Budget {
    items: usize,
    bytes: usize,
}

impl Budget {
    const EMPTY: Self = Self { items: 0, bytes: 2 }; // JSON array delimiters

    fn check_count(&self, count: usize) -> Result<(), NodeError> {
        if count > MAX_ITEMS - self.items {
            return Err(NodeError::Execution(
                "Slack output exceeds 100,000 items".into(),
            ));
        }
        Ok(())
    }

    // A compact 10 MiB array can exhaust guest memory before Value parsing
    // finishes. Count only potentially oversized lists using zero-sized elements.
    fn preflight(&self, bytes: &[u8]) -> Result<(), NodeError> {
        if bytes.len() > (MAX_ITEMS - self.items) * 2
            && bytes.trim_ascii_start().starts_with(b"[")
            && let Ok(items) = serde_json::from_slice::<Vec<serde::de::IgnoredAny>>(bytes)
        {
            self.check_count(items.len())?;
        }
        Ok(())
    }

    fn charge(&mut self, size: usize) -> Result<(), NodeError> {
        let bytes = self.bytes + usize::from(self.items != 0) + size;
        if bytes > MAX_BYTES {
            return Err(NodeError::Execution("Slack output exceeds 16 MiB".into()));
        }
        self.bytes = bytes;
        self.items += 1;
        Ok(())
    }
}

// Protocol 0.3 calls every window on one fresh instance. Retain only counters.
thread_local! {
    static BUDGET: Cell<Budget> = const { Cell::new(Budget::EMPTY) };
}

struct Slack;

impl api::exports::wormation::node::node::Guest for Slack {
    fn descriptors() -> Vec<Descriptor> {
        vec![Descriptor{kind:KIND.into(),display_name:"Slack".into(),category:"Integrations".into(),
            description:"Send a message or list channels in a Slack workspace.".into(),
            icon:"brand:slack".into(),inputs:vec!["main".into()],outputs:vec!["main".into()],
            dynamic_outputs:false,automatic_retry:true,requires:vec![Capability::Batch,Capability::Http,Capability::Expressions],
            config_schema:json!({"requiredHttpCredential":true,"httpBodyMiB":10,"fields":[
                {"name":"operation","label":"Operation","type":"select","default":"send","options":[{"value":"send","label":"Send message"},{"value":"channels","label":"List channels"}],"runtimeExpression":false},
                {"name":"baseUrl","label":"API base URL","type":"string","default":BASE,"runtimeExpression":false},
                {"name":"query","label":"Query parameters","type":"keyValue","templateKeyValues":true,"expression":true},
                {"name":"body","label":"JSON payload","type":"code","expression":true,"default":"{}","showIf":{"operation":["send"]}},
                {"name":"useRawData","label":"Raw data (full response)","type":"boolean","widget":"checkbox","default":false,"runtimeExpression":false,
                 "description":"Include status, headers and body in one item per request. Leave unchecked to return Slack data directly and split top-level arrays."}
            ]}).to_string()}]
    }
    fn output_ports(_: String, _: String) -> Vec<String> {
        vec!["main".into()]
    }
    fn execute(kind: String, ctx: Context) -> Result<NodeResult, NodeError> {
        if kind != KIND || ctx.resumed {
            return Err(NodeError::Config(
                "Expected a fresh Slack invocation".into(),
            ));
        }
        execute_window(ctx, |method, config, source| {
            let req = request(method, config, |field| {
                serde_json::from_str(&host::render(field, source)?)
                    .map_err(|_| format!("Invalid {field}"))
            })?;
            host::http_fetch(&req)
        })
    }
}
api::export_v3!(Slack with_types_in api);

fn execute_window(
    ctx: Context,
    mut fetch: impl FnMut(&str, &Value, &Source) -> Result<host::HttpResponse, String>,
) -> Result<NodeResult, NodeError> {
    let batch = ctx
        .batch
        .ok_or_else(|| NodeError::Config("Expected a batch window".into()))?;
    let config: Value = serde_json::from_str(&ctx.config)
        .map_err(|_| NodeError::Config("Invalid configuration".into()))?;
    let method = validate(&config).map_err(NodeError::Config)?;
    let raw = match config.get("useRawData") {
        None => false,
        Some(Value::Bool(raw)) => *raw,
        _ => {
            return Err(NodeError::Config(
                "Raw data (full response) must be a boolean".into(),
            ));
        }
    };
    let mut budget = if batch.offset == 0 {
        Budget::EMPTY
    } else {
        BUDGET.get()
    };
    let mut rows = Vec::new();
    for port in ctx.inputs.iter().filter(|p| p.port == "main") {
        let items: Vec<serde::de::IgnoredAny> = serde_json::from_str(&port.items)
            .map_err(|_| NodeError::Config("Invalid input".into()))?;
        for index in 0..items.len() {
            let source = Source {
                port: "main".into(),
                index: batch.offset + index as u32,
            };
            let reply = fetch(method, &config, &source);
            if !raw
                && let Ok(reply) = &reply
                && (200..300).contains(&reply.status)
            {
                budget.preflight(&reply.body)?;
            }
            let result = reply.and_then(|reply| response(reply, raw));
            match result {
                Ok(body) => emit(body, source, &mut budget, &mut rows)?,
                Err(message) => {
                    rows.push(Outcome::Failure(ItemError {
                        origin: source,
                        message,
                    }));
                    if !ctx.collect_item_errors {
                        break;
                    }
                }
            }
        }
    }
    BUDGET.set(budget);
    Ok(NodeResult::Output(rows))
}

fn validate(config: &Value) -> Result<&'static str, String> {
    if config["baseUrl"]
        .as_str()
        .unwrap_or(BASE)
        .trim_end_matches('/')
        != BASE
    {
        return Err("Use https://slack.com for Slack".into());
    }
    match config["operation"].as_str().unwrap_or("send") {
        "channels" => Ok("GET"),
        "send" => Ok("POST"),
        _ => Err("select a supported operation".into()),
    }
}

fn text(value: &Value) -> String {
    match value {
        Value::Null => String::new(),
        Value::String(s) => s.clone(),
        other => other.to_string(),
    }
}

fn request(
    method: &str,
    config: &Value,
    render: impl Fn(&str) -> Result<Value, String>,
) -> Result<host::HttpRequest, String> {
    let mut url = Url::parse(BASE).unwrap();
    url.set_path(if method == "POST" {
        "/api/chat.postMessage"
    } else {
        "/api/conversations.list"
    });
    if let Some(raw) = config["query"].as_array() {
        let rendered = render("query")?;
        let pairs = rendered
            .as_array()
            .filter(|a| a.len() == raw.len())
            .ok_or("Invalid query pairs")?;
        for (original, pair) in raw.iter().zip(pairs) {
            if original["name"]
                .as_str()
                .is_some_and(|s| !s.trim().is_empty())
            {
                url.query_pairs_mut()
                    .append_pair(&text(&pair["name"]), &text(&pair["value"]));
            }
        }
    }
    let mut req = host::HttpRequest {
        url: url.into(),
        method: method.into(),
        headers: vec![],
        body: None,
        timeout_ms: 30000,
        max_response_bytes: LIMIT,
    };
    if method == "POST" {
        let raw = if config["body"].is_string() {
            text(&render("body")?)
        } else {
            "{}".into()
        };
        let value: Value = if raw.trim().is_empty() {
            Value::Null
        } else {
            serde_json::from_str(&raw).map_err(|_| "body is not valid JSON")?
        };
        req.body = Some(value.to_string().into_bytes());
        req.headers
            .push(("content-type".into(), "application/json".into()));
    }
    Ok(req)
}

fn response(reply: host::HttpResponse, raw: bool) -> Result<Value, String> {
    let body: Value = if reply.body.is_empty() {
        Value::Null
    } else {
        serde_json::from_slice(&reply.body).map_err(|_| "response is not valid JSON")?
    };
    if !(200..300).contains(&reply.status) {
        return Err(format!(
            "request failed with status {}: {}",
            reply.status,
            String::from_utf8_lossy(&reply.body)
                .chars()
                .take(500)
                .collect::<String>()
        ));
    }
    if !raw {
        return Ok(body);
    }
    let mut headers = serde_json::Map::new();
    for (name, value) in reply.headers {
        match headers.get_mut(&name) {
            Some(Value::String(previous)) => {
                previous.push_str(", ");
                previous.push_str(&value);
            }
            _ => {
                headers.insert(name, Value::String(value));
            }
        }
    }
    let mut envelope = json!({"status":reply.status});
    envelope["headers"] = Value::Object(headers);
    envelope["body"] = body;
    Ok(envelope)
}

fn emit(
    body: Value,
    source: Source,
    budget: &mut Budget,
    rows: &mut Vec<Outcome>,
) -> Result<(), NodeError> {
    let values = match body {
        Value::Array(values) => values,
        Value::Null => vec![json!({})],
        other => vec![other],
    };
    budget.check_count(values.len())?;
    for value in values {
        let item = if value.is_object() {
            value.to_string()
        } else {
            format!(r#"{{"value":{value}}}"#)
        };
        budget.charge(item.len())?;
        rows.push(Outcome::Item(OutputItem {
            port: "main".into(),
            item,
            origin: Some(source.clone()),
        }));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn default_send_and_destination_guard() {
        let config = json!({});
        let req = request(validate(&config).unwrap(), &config, |_| unreachable!()).unwrap();
        assert_eq!(req.url, "https://slack.com/api/chat.postMessage");
        assert_eq!(req.method, "POST");
        assert_eq!(req.body.unwrap(), b"{}");
        assert!(validate(&json!({"baseUrl":"https://slack.com.example"})).is_err());
        assert!(validate(&json!({"operation":"delete"})).is_err());
    }
    #[test]
    fn channels_preserves_query_order_and_ignores_body() {
        let config = json!({"operation":"channels","body":"{","query":[{"name":"limit","value":"1"},{"name":"cursor","value":"a+/="}]});
        let req = request(validate(&config).unwrap(), &config, |key| {
            assert_eq!(key, "query");
            Ok(config[key].clone())
        })
        .unwrap();
        assert_eq!(
            req.url,
            "https://slack.com/api/conversations.list?limit=1&cursor=a%2B%2F%3D"
        );
        assert!(req.body.is_none());
    }
    fn window(config: Value, offset: u32, total: u32) -> Context {
        Context {
            config: config.to_string(),
            batch: Some(BatchWindow { offset, total }),
            inputs: vec![PortItems {
                port: "main".into(),
                items: Value::Array(vec![json!({}); (total - offset).min(15) as usize]).to_string(),
            }],
            node_id: "step".into(),
            run_id: "run".into(),
            resumed: false,
            collect_item_errors: false,
        }
    }

    fn reply(body: &str) -> host::HttpResponse {
        host::HttpResponse {
            status: 200,
            headers: vec![("x".into(), "a".into()), ("x".into(), "b".into())],
            body: body.as_bytes().to_vec(),
        }
    }

    fn items(result: NodeResult) -> Vec<(u32, Value)> {
        let NodeResult::Output(rows) = result else {
            panic!("unexpected suspension")
        };
        rows.into_iter()
            .map(|row| {
                let Outcome::Item(item) = row else {
                    panic!("unexpected failure")
                };
                let source = item.origin.unwrap();
                assert_eq!(item.port, "main");
                assert_eq!(source.port, "main");
                (source.index, serde_json::from_str(&item.item).unwrap())
            })
            .collect()
    }

    #[test]
    fn static_output_flag_and_operator_retry_support() {
        use api::exports::wormation::node::node::Guest;
        let descriptor = Slack::descriptors().pop().unwrap();
        assert!(descriptor.automatic_retry);
        let schema = wormation_plugin_sdk::forms::schema(
            serde_json::from_str(&descriptor.config_schema).unwrap(),
        )
        .unwrap();
        let field = &schema["fields"][4];
        assert_eq!(field["name"], "useRawData");
        assert_eq!(field["label"], "Raw data (full response)");
        assert_eq!(field["type"], "boolean");
        assert_eq!(field["widget"], "checkbox");
        assert_eq!(field["default"], false);
        assert_eq!(field["runtimeExpression"], false);
        for invalid in [json!(null), json!("false"), json!(1), json!([]), json!({})] {
            let ctx = window(json!({"useRawData":invalid}), 0, 1);
            assert!(matches!(
                execute_window(ctx, |_, _, _| panic!("dispatched")),
                Err(NodeError::Config(_))
            ));
        }
    }

    #[test]
    fn exact_items_in_both_modes() {
        for (body, direct) in [
            (
                r#"{"id":7,"body":"note","headers":[],"status":"open"}"#,
                json!([{"id":7,"body":"note","headers":[],"status":"open"}]),
            ),
            (
                r#"{"items":[1,2],"next":"p"}"#,
                json!([{"items":[1,2],"next":"p"}]),
            ),
            (
                r#"[{"id":1},2,null,[3],2]"#,
                json!([{"id":1},{"value":2},{"value":null},{"value":[3]},{"value":2}]),
            ),
            ("[]", json!([])),
            ("null", json!([{}])),
            ("", json!([{}])),
            ("false", json!([{"value":false}])),
            (r#""ok""#, json!([{"value":"ok"}])),
            (r#""""#, json!([{"value":""}])),
            (
                r#"{"ok":false,"error":"channel_not_found"}"#,
                json!([{"ok":false,"error":"channel_not_found"}]),
            ),
            (
                r#"{"ok":true,"channels":[],"response_metadata":{"next_cursor":"c"}}"#,
                json!([{"ok":true,"channels":[],"response_metadata":{"next_cursor":"c"}}]),
            ),
        ] {
            for config in [
                json!({}),
                json!({"useRawData":false}),
                json!({"useRawData":true}),
            ] {
                let expected = if config["useRawData"] == true {
                    let parsed = if body.is_empty() {
                        Value::Null
                    } else {
                        serde_json::from_str(body).unwrap()
                    };
                    json!([{"status":200,"headers":{"x":"a, b"},"body":parsed}])
                } else {
                    direct.clone()
                };
                let mut calls = 0;
                let result = execute_window(window(config, 0, 1), |_, _, _| {
                    calls += 1;
                    Ok(reply(body))
                })
                .unwrap();
                assert_eq!(calls, 1);
                assert_eq!(
                    items(result),
                    expected
                        .as_array()
                        .unwrap()
                        .iter()
                        .cloned()
                        .map(|v| (0, v))
                        .collect::<Vec<_>>()
                );
            }
        }
    }

    #[test]
    fn expansion_preserves_original_indices_across_windows() {
        let mut calls = vec![];
        let mut rows = vec![];
        for offset in [0, 15] {
            rows.extend(items(
                execute_window(window(json!({}), offset, 16), |_, _, s| {
                    calls.push(s.index);
                    Ok(reply(match s.index {
                        1 => "[1,2]",
                        15 => "[15]",
                        _ => "[]",
                    }))
                })
                .unwrap(),
            ));
        }
        assert_eq!(calls, (0..16).collect::<Vec<_>>());
        assert_eq!(
            rows,
            vec![
                (1, json!({"value":1})),
                (1, json!({"value":2})),
                (15, json!({"value":15}))
            ]
        );
    }

    #[test]
    fn one_origin_per_send_receipt() {
        for offset in [0, 15] {
            let result = execute_window(window(json!({}), offset, 16), |method, _, s| {
                assert_eq!(method, "POST");
                Ok(reply(
                    &json!({"ok":true,"ts":s.index.to_string()}).to_string(),
                ))
            })
            .unwrap();
            let expected = (offset..(offset + 15).min(16))
                .map(|i| (i, json!({"ok":true,"ts":i.to_string()})))
                .collect::<Vec<_>>();
            assert_eq!(items(result), expected);
        }
    }

    #[test]
    fn default_send_attempts_failed_and_uncertain_posts_once() {
        for lost in [false, true] {
            let mut calls = vec![];
            let result = execute_window(window(json!({}), 0, 2), |method, _, source| {
                calls.push((method.to_owned(), source.index));
                if lost {
                    Err("lost acknowledgement".into())
                } else {
                    Ok(host::HttpResponse {
                        status: 429,
                        ..reply("{}")
                    })
                }
            })
            .unwrap();
            assert_eq!(calls, [("POST".to_owned(), 0)]);
            let NodeResult::Output(rows) = result else {
                panic!("unexpected suspension")
            };
            assert!(
                matches!(rows.as_slice(), [Outcome::Failure(error)] if error.origin.index == 0)
            );
        }
    }

    #[test]
    fn failures_stop_or_collect_without_replay() {
        for raw in [false, true] {
            for collect in [false, true] {
                let mut ctx = window(json!({"useRawData":raw}), 15, 19);
                ctx.collect_item_errors = collect;
                let mut calls = vec![];
                let NodeResult::Output(rows) = execute_window(ctx, |_, _, s| {
                    calls.push(s.index);
                    match s.index {
                        15 => Ok(host::HttpResponse {
                            status: 429,
                            ..reply("{}")
                        }),
                        16 => Ok(reply("invalid")),
                        17 => Err("lost acknowledgement".into()),
                        _ => Ok(reply("{}")),
                    }
                })
                .unwrap() else {
                    panic!()
                };
                assert_eq!(
                    calls,
                    if collect {
                        vec![15, 16, 17, 18]
                    } else {
                        vec![15]
                    }
                );
                assert_eq!(rows.len(), calls.len());
                for (i, row) in rows.iter().enumerate() {
                    if i == 3 {
                        assert!(
                            matches!(row,Outcome::Item(item) if item.origin.as_ref().unwrap().index == 18)
                        );
                    } else {
                        let Outcome::Failure(error) = row else {
                            panic!()
                        };
                        assert_eq!(error.origin.port, "main");
                        assert_eq!(error.origin.index, 15 + i as u32);
                        assert!(
                            error
                                .message
                                .contains(["429", "valid JSON", "lost acknowledgement"][i])
                        );
                    }
                }
            }
        }
    }

    #[test]
    fn item_limit_spans_windows_and_resets_per_execution() {
        let first = execute_window(window(json!({}), 0, 16), |_, _, s| {
            Ok(if s.index == 0 {
                reply(&format!("[{}0]", "0,".repeat(MAX_ITEMS - 1)))
            } else {
                reply("[]")
            })
        })
        .unwrap();
        assert!(matches!(first,NodeResult::Output(rows) if rows.len()==MAX_ITEMS));
        assert!(
            matches!(execute_window(window(json!({}),15,16), |_,_,_| Ok(reply("{}"))), Err(NodeError::Execution(e)) if e.contains("100,000"))
        );
        assert!(execute_window(window(json!({}), 0, 1), |_, _, _| Ok(reply("{}"))).is_ok());
    }

    #[test]
    fn byte_limit_includes_array_framing_across_windows() {
        let size = (MAX_BYTES - 4) / 2;
        let large = format!(r#"{{"s":"{}"}}"#, "x".repeat(size - 8));
        assert_eq!(large.len(), size);
        for extra in [1, 2] {
            execute_window(window(json!({}), 0, 16), |_, _, s| {
                Ok(if s.index == 0 {
                    reply(&large)
                } else {
                    reply("[]")
                })
            })
            .unwrap();
            let next = large.replace("\"}", &format!("{}\"}}", "x".repeat(extra)));
            let result = execute_window(window(json!({}), 15, 16), |_, _, _| Ok(reply(&next)));
            if extra == 1 {
                assert!(result.is_ok());
            } else {
                assert!(matches!(result,Err(NodeError::Execution(e)) if e.contains("16 MiB")));
            }
        }
    }
}
