use super::*;
use crate::auth::Scope::{ExecutionRead, StatusWrite};
use axum::{Json, extract::Request, http::StatusCode, response::IntoResponse};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use jsonwebtoken::{Algorithm, Header, encode, get_current_timestamp};
use rsa::{RsaPrivateKey, pkcs1::EncodeRsaPrivateKey, traits::PublicKeyParts};
use serde_json::{Value, json};
use std::sync::{Mutex, OnceLock};

const REPO: &str = "executor/dynamic-actions";
const SHA: &str = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
const SOURCE: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";

fn key() -> &'static RsaPrivateKey {
    static KEY: OnceLock<RsaPrivateKey> = OnceLock::new();
    KEY.get_or_init(|| RsaPrivateKey::new(&mut rand::thread_rng(), 2048).unwrap())
}

fn signing_key() -> EncodingKey {
    EncodingKey::from_rsa_der(key().to_pkcs1_der().unwrap().as_bytes())
}

fn run() -> Value {
    json!({"id":42,"run_attempt":2,"head_sha":SHA,"event":"push","head_branch":"org/widget",
        "repository":{"full_name":REPO},"head_repository":{"full_name":REPO},
        "path":".github/workflows/check.yml","status":"completed","conclusion":"success"})
}

#[derive(Default)]
struct Calls {
    current_run: Option<Value>,
    paths: Vec<String>,
    reads: Vec<String>,
    writes: Vec<Value>,
}

async fn mock(calls: Arc<Mutex<Calls>>, request: Request) -> impl IntoResponse {
    let path = request.uri().to_string();
    calls.lock().unwrap().paths.push(path.clone());
    if path.starts_with("/repos/executor/dynamic-actions/") && !path.ends_with("/installation") {
        calls.lock().unwrap().reads.push(
            request.headers()["authorization"]
                .to_str()
                .unwrap()
                .to_owned(),
        );
    }
    let response = match path.as_str() {
        "/jwks" => {
            json!({"keys":[{"kty":"RSA","kid":"current","alg":"RS256","n":URL_SAFE_NO_PAD.encode(key().n().to_bytes_be()),"e":"AQAB"}]})
        }
        "/repos/executor/dynamic-actions/actions/runs/42" => calls
            .lock()
            .unwrap()
            .current_run
            .clone()
            .unwrap_or_else(run),
        "/repos/executor/dynamic-actions/actions/runs/42/attempts/2/jobs" => {
            json!({"jobs":[{"run_id":42,"head_sha":SHA}]})
        }
        "/repos/executor/dynamic-actions/contents/.github/dynamic-status.yml" => {
            json!({"schema_version":1,"execution_repository":REPO,"credential_groups":{"default":{"owners":["org"]}}})
        }
        value if value.ends_with(&format!("/source.yml?ref={SHA}")) => {
            json!({"schema_version":2,"execution_repository":REPO,"source":{"repository":"org/widget","ref_type":"branch","ref_name":"main","sha":SOURCE,"run_id":123,"run_attempt":1}})
        }
        value if value.ends_with(&format!("/workflows?ref={SHA}")) => {
            json!([{"path":".github/workflows/check.yml","type":"file"}])
        }
        value if value.ends_with(&format!("/check.yml?ref={SHA}")) => {
            json!({"name":"[widget]   Check"})
        }
        "/repos/org/widget/installation" => json!({"id":1}),
        "/repos/other/widget/installation" => json!({"id":2}),
        "/repos/executor/dynamic-actions/installation" => json!({"id":3}),
        value if value.ends_with("/access_tokens") => {
            assert_eq!(request.method(), "POST");
            let body = axum::body::to_bytes(request.into_body(), 4096)
                .await
                .unwrap();
            let payload: Value = serde_json::from_slice(&body).unwrap();
            let (name, status_token) = match value {
                "/app/installations/1/access_tokens" => ("widget", "one"),
                "/app/installations/2/access_tokens" => ("widget", "two"),
                "/app/installations/3/access_tokens" => ("dynamic-actions", "three"),
                _ => panic!("unexpected installation: {value}"),
            };
            assert_eq!(payload["repositories"], json!([name]));
            let token = if payload["permissions"] == json!({"statuses":"write"}) {
                status_token
            } else {
                assert_eq!(
                    payload["permissions"],
                    json!({"actions":"read","contents":"read"})
                );
                "reader"
            };
            json!({"token":token,"expires_at":"2099-01-01T00:00:00Z"})
        }
        value if value.contains("/commits/") => {
            assert_eq!(request.headers()["authorization"], "Bearer one");
            json!([])
        }
        value if value == format!("/repos/org/widget/statuses/{SOURCE}") => {
            assert_eq!(request.method(), "POST");
            assert_eq!(request.headers()["authorization"], "Bearer one");
            let body = axum::body::to_bytes(request.into_body(), 4096)
                .await
                .unwrap();
            calls
                .lock()
                .unwrap()
                .writes
                .push(serde_json::from_slice(&body).unwrap());
            json!({})
        }
        _ => panic!("unexpected path: {path}"),
    };
    Json(response)
}

async fn serve(app: Router) -> String {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
    format!("http://{address}")
}

async fn fixture() -> (Relay, Arc<Mutex<Calls>>) {
    let calls = Arc::new(Mutex::new(Calls::default()));
    let log = calls.clone();
    let api = serve(Router::new().fallback(move |request| mock(log, request))).await;
    (
        Relay {
            client: reqwest::Client::new(),
            jwks: format!("{api}/jwks"),
            api,
            audience: "tsugeru-status".into(),
            allowed: vec![REPO.into()],
            app_id: 1,
            key: signing_key(),
            execution_token: None,
            keys: Default::default(),
            tokens: Default::default(),
        },
        calls,
    )
}

fn jwt(repo: &str, expiry: u64, kid: &str) -> String {
    let mut header = Header::new(Algorithm::RS256);
    header.kid = Some(kid.into());
    encode(&header,&json!({"iss":"https://token.actions.githubusercontent.com","aud":"tsugeru-status","repository":repo,"exp":expiry}),&signing_key()).unwrap()
}

#[tokio::test]
async fn first_attempt_reports_pending_before_jobs_exist() {
    let (relay, calls) = fixture().await;
    let base = serve(router(relay)).await;
    let client = reqwest::Client::new();
    for status in ["queued", "in_progress"] {
        let mut current = run();
        current["run_attempt"] = json!(1);
        current["status"] = json!(status);
        current["conclusion"] = Value::Null;
        calls.lock().unwrap().current_run = Some(current);
        let response = client
            .post(format!("{base}/v1/report"))
            .bearer_auth(jwt(REPO, get_current_timestamp() + 300, "current"))
            .json(&json!({"execution_repository":REPO,"execution_sha":SHA,"run_id":"42","run_attempt":"1"}))
            .send().await.unwrap();
        assert_eq!(response.status(), StatusCode::NO_CONTENT);
        let log = calls.lock().unwrap();
        assert!(!log.paths.iter().any(|path| path.ends_with("/jobs")));
        let written = log.writes.last().unwrap();
        assert_eq!(written["state"], "pending");
        assert_eq!(
            written["description"],
            "Running on executor/dynamic-actions · main (#123.1)"
        );
    }
}

#[tokio::test]
async fn authenticated_report_and_rejections() {
    let (relay, calls) = fixture().await;
    let base = serve(router(relay)).await;
    let client = reqwest::Client::new();
    for path in ["healthz", "readyz"] {
        assert_eq!(
            client
                .get(format!("{base}/{path}"))
                .send()
                .await
                .unwrap()
                .status(),
            StatusCode::OK
        );
    }
    let future = get_current_timestamp() + 300;
    let valid = jwt(REPO, future, "current");
    for (repo, token, expected) in [
        (REPO, valid.clone(), 204),
        (REPO, jwt(REPO, 1, "current"), 401),
        (REPO, format!("{valid}bad"), 401),
        (REPO, jwt("bad/repo", future, "current"), 403),
        ("bad/repo", jwt("bad/repo", future, "current"), 403),
        (REPO, jwt(REPO, future, "rotated"), 401),
    ] {
        let response=client.post(format!("{base}/v1/report")).bearer_auth(token).json(&json!({"execution_repository":repo,"execution_sha":SHA,"run_id":"42","run_attempt":"2"})).send().await.unwrap();
        assert_eq!(response.status().as_u16(), expected);
    }
    let log = calls.lock().unwrap();
    assert_eq!(log.reads, ["Bearer reader"; 6]);
    assert_eq!(log.paths.iter().filter(|path| *path == "/jwks").count(), 2);
    assert_eq!(
        log.writes,
        vec![
            json!({"context":"dynamic / Check","description":"Passed on executor/dynamic-actions · main (#123.1)","state":"success","target_url":"https://github.com/executor/dynamic-actions/actions/runs/42"})
        ]
    );
}

#[tokio::test]
async fn execution_override_only_replaces_execution_reads() {
    let (mut relay, calls) = fixture().await;
    relay.execution_token = Some("override".into());
    let base = serve(router(relay)).await;
    let response = reqwest::Client::new().post(format!("{base}/v1/report"))
        .bearer_auth(jwt(REPO, get_current_timestamp() + 300, "current"))
        .json(&json!({"execution_repository":REPO,"execution_sha":SHA,"run_id":"42","run_attempt":"2"}))
        .send().await.unwrap();
    assert_eq!(response.status(), StatusCode::NO_CONTENT);
    let log = calls.lock().unwrap();
    assert_eq!(log.reads, ["Bearer override"; 6]);
    assert!(
        !log.paths
            .iter()
            .any(|path| path == "/repos/executor/dynamic-actions/installation")
    );
    assert_eq!(log.writes.len(), 1);
}

#[tokio::test]
async fn installation_tokens_are_scoped_and_refreshed() {
    let (mut relay, calls) = fixture().await;
    relay.execution_token = Some(String::new());
    for _ in 0..2 {
        assert_eq!(
            relay.token("org/widget", ExecutionRead).await.unwrap(),
            "reader"
        );
        assert_eq!(relay.token("org/widget", StatusWrite).await.unwrap(), "one");
        assert_eq!(
            relay.token("other/widget", StatusWrite).await.unwrap(),
            "two"
        );
    }
    relay
        .tokens
        .lock()
        .await
        .get_mut(&("org/widget".into(), StatusWrite))
        .unwrap()
        .1 = get_current_timestamp() + 299;
    assert_eq!(relay.token("org/widget", StatusWrite).await.unwrap(), "one");
    assert_eq!(
        relay.token("org/widget", ExecutionRead).await.unwrap(),
        "reader"
    );
    let log = calls.lock().unwrap();
    assert_eq!(
        log.paths
            .iter()
            .filter(|path| *path == "/app/installations/1/access_tokens")
            .count(),
        3
    );
    assert_eq!(
        log.paths
            .iter()
            .filter(|path| *path == "/app/installations/2/access_tokens")
            .count(),
        1
    );
}

#[test]
fn automatic_status_parity() {
    let mut source = status::Source {
        repository: "org/widget".into(),
        ref_type: "branch".into(),
        ref_name: "main".into(),
        sha: SOURCE.into(),
        run_id: 123,
        run_attempt: 2,
    };
    let mut run: status::Run = serde_json::from_value(run()).unwrap();
    for (phase, conclusion, state, result) in [
        ("queued", None, "pending", "Running"),
        (
            "completed",
            Some("cancelled"),
            "failure",
            "Failed (cancelled)",
        ),
        ("completed", None, "failure", "Failed (unknown)"),
    ] {
        run.status = phase.into();
        run.conclusion = conclusion.map(String::from);
        let status = status::Status::new(&source, &run, "dynamic / Check".into());
        assert_eq!(status.state, state);
        assert_eq!(status.generation(), Some((123, 2)));
        assert_eq!(
            status.description.unwrap(),
            format!("{result} on executor/dynamic-actions · main (#123.2)")
        );
    }
    source.ref_name = "茶".repeat(200);
    let mut status = status::Status::new(&source, &run, "dynamic / Check".into());
    assert_eq!(status.description.as_ref().unwrap().chars().count(), 140);
    assert_eq!(status.generation(), Some((123, 2)));
    for legacy in [
        "Source run 125, attempt 1: passed",
        "Dynamic dispatch: source run 125, attempt 1",
    ] {
        status.description = Some(legacy.into());
        assert_eq!(status.generation(), Some((125, 1)));
    }
    let contexts = status::contexts(
        [
            ("a.yml".into(), "[WiDget] Check".into()),
            ("b.yml".into(), "check".into()),
            ("c.yml".into(), "Dispatch".into()),
            ("d.yml".into(), "[Other] Check".into()),
        ]
        .into(),
        "widget",
    );
    assert_eq!(contexts["a.yml"], "dynamic / Check (a.yml)");
    assert_eq!(contexts["c.yml"], "dynamic / Dispatch (c.yml)");
    assert_eq!(contexts["d.yml"], "dynamic / [Other] Check");
    assert_eq!(
        status::workflow_name(".github/workflows/test.yml", "on: push"),
        "test.yml"
    );
}
