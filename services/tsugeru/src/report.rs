use crate::auth::{Scope, TokenCache};
use crate::status::{Run, Source, Status, contexts, workflow_name};
use axum::{
    Json,
    extract::State,
    http::{HeaderMap, StatusCode},
};
use jsonwebtoken::{EncodingKey, jwk::JwkSet};
use reqwest::{Client, RequestBuilder};
use serde::{Deserialize, de::DeserializeOwned};
use std::{
    collections::{BTreeMap, HashMap},
    sync::Arc,
    time::Instant,
};
use tokio::sync::Mutex;

pub type Result<T> = std::result::Result<T, StatusCode>;
pub fn upstream(error: impl std::fmt::Display) -> StatusCode {
    tracing::warn!(%error,"upstream request failed");
    StatusCode::BAD_GATEWAY
}

pub struct Relay {
    pub client: Client,
    pub api: String,
    pub jwks: String,
    pub audience: String,
    pub allowed: Vec<String>,
    pub app_id: u64,
    pub key: EncodingKey,
    pub execution_token: Option<String>,
    pub keys: Mutex<Option<(Instant, JwkSet)>>,
    pub tokens: Mutex<TokenCache>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Report {
    execution_repository: String,
    execution_sha: String,
    run_id: String,
    run_attempt: String,
}

#[derive(Deserialize)]
struct Config {
    schema_version: u8,
    execution_repository: String,
    credential_groups: HashMap<String, Group>,
}
#[derive(Deserialize)]
struct Group {
    owners: Vec<String>,
}
#[derive(Deserialize)]
struct Metadata {
    schema_version: u8,
    execution_repository: String,
    source: Source,
}
#[derive(Deserialize)]
struct File {
    path: String,
    #[serde(rename = "type")]
    kind: String,
}
#[derive(Deserialize)]
struct Jobs {
    jobs: Vec<Job>,
}
#[derive(Deserialize)]
struct Job {
    run_id: u64,
    head_sha: String,
}

fn valid_sha(value: &str) -> bool {
    matches!(value.len(), 40 | 64) && value.bytes().all(|byte| byte.is_ascii_hexdigit())
}

fn valid_segment(value: &str) -> bool {
    !matches!(value, "" | "." | "..")
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"._-".contains(&byte))
}

impl Relay {
    pub async fn json<T: DeserializeOwned>(&self, request: RequestBuilder) -> Result<T> {
        request
            .send()
            .await
            .map_err(upstream)?
            .error_for_status()
            .map_err(upstream)?
            .json()
            .await
            .map_err(upstream)
    }
    fn read(&self, url: &str, token: &str) -> RequestBuilder {
        self.client.get(url).bearer_auth(token)
    }
    async fn raw(&self, url: &str, token: &str) -> Result<String> {
        self.read(url, token)
            .header("Accept", "application/vnd.github.raw+json")
            .send()
            .await
            .map_err(upstream)?
            .error_for_status()
            .map_err(upstream)?
            .text()
            .await
            .map_err(upstream)
    }
    async fn context(
        &self,
        base: &str,
        sha: &str,
        path: &str,
        token: &str,
        repository: &str,
    ) -> Result<String> {
        let files: Vec<File> = self
            .json(self.read(
                &format!("{base}/contents/.github/workflows?ref={sha}"),
                token,
            ))
            .await?;
        let mut names = BTreeMap::new();
        for file in files {
            let Some(name) = file.path.strip_prefix(".github/workflows/") else {
                continue;
            };
            if name == "dyn-receipt.yml" || !(name.ends_with(".yml") || name.ends_with(".yaml")) {
                continue;
            }
            if file.kind != "file" || name.contains('/') {
                return Err(StatusCode::FORBIDDEN);
            }
            let mut url = reqwest::Url::parse(base).map_err(upstream)?;
            url.path_segments_mut()
                .map_err(|_| StatusCode::BAD_GATEWAY)?
                .extend(["contents", ".github", "workflows", name]);
            url.query_pairs_mut().append_pair("ref", sha);
            let raw = self.raw(url.as_str(), token).await?;
            names.insert(file.path.clone(), workflow_name(&file.path, &raw));
        }
        contexts(names, repository)
            .remove(path)
            .ok_or(StatusCode::FORBIDDEN)
    }
    async fn publish(&self, source: &Source, status: Status) -> Result<()> {
        let repo = &source.repository;
        let token = self.token(repo, Scope::StatusWrite).await?;
        let base = format!("{}/repos/{repo}", self.api);
        for page in 1.. {
            let previous: Vec<Status> = self
                .json(
                    self.client
                        .get(format!(
                            "{base}/commits/{}/statuses?per_page=100&page={page}",
                            source.sha
                        ))
                        .bearer_auth(&token),
                )
                .await?;
            if let Some(last) = previous
                .iter()
                .find(|item| item.context.eq_ignore_ascii_case(&status.context))
            {
                if last == &status || last.generation() > status.generation() {
                    return Ok(());
                }
                break;
            }
            if previous.len() < 100 {
                break;
            }
        }
        let response = self
            .client
            .post(format!("{base}/statuses/{}", source.sha))
            .bearer_auth(token)
            .json(&status)
            .send()
            .await
            .map_err(upstream)?;
        if !response.status().is_success() {
            return Err(upstream(response.status()));
        }
        tracing::info!(
            repo,
            context = status.context,
            state = status.state,
            "posted status"
        );
        Ok(())
    }
}

pub async fn handle(
    State(relay): State<Arc<Relay>>,
    headers: HeaderMap,
    Json(input): Json<Report>,
) -> Result<StatusCode> {
    let jwt = headers
        .get("authorization")
        .and_then(|header| header.to_str().ok()?.strip_prefix("Bearer "))
        .ok_or(StatusCode::UNAUTHORIZED)?;
    let repo = &input.execution_repository;
    relay.verify(jwt, repo).await?;
    let sha = &input.execution_sha;
    let id = input
        .run_id
        .parse::<u64>()
        .map_err(|_| StatusCode::BAD_REQUEST)?;
    let attempt = input
        .run_attempt
        .parse::<u64>()
        .map_err(|_| StatusCode::BAD_REQUEST)?;
    if !valid_sha(sha) || id == 0 || attempt == 0 {
        return Err(StatusCode::BAD_REQUEST);
    }
    let base = format!("{}/repos/{repo}", relay.api);
    let runs = format!("{base}/actions/runs/{id}");
    let token = relay.token(repo, Scope::ExecutionRead).await?;
    let run: Run = relay.json(relay.read(&runs, &token)).await?;
    if run.id != id
        || run.run_attempt != attempt
        || run.head_sha != *sha
        || run.event != "push"
        || run.repository.full_name != *repo
        || run.head_repository.full_name != *repo
    {
        return Err(StatusCode::FORBIDDEN);
    }
    if run.path == ".github/workflows/dyn-receipt.yml" {
        return Ok(StatusCode::NO_CONTENT);
    }
    let config: Config = yaml_serde::from_str(
        &relay
            .raw(
                &format!("{base}/contents/.github/dynamic-status.yml"),
                &token,
            )
            .await?,
    )
    .map_err(upstream)?;
    let metadata: Metadata = yaml_serde::from_str(
        &relay
            .raw(
                &format!("{base}/contents/.github/source.yml?ref={sha}"),
                &token,
            )
            .await?,
    )
    .map_err(upstream)?;
    let source = metadata.source;
    let (owner, name) = source
        .repository
        .split_once('/')
        .ok_or(StatusCode::FORBIDDEN)?;
    let branch = match source.ref_type.as_str() {
        "branch" => source.repository.clone(),
        "tag" => format!("{}-{name}", source.ref_name),
        _ => return Err(StatusCode::FORBIDDEN),
    };
    if config.schema_version != 1
        || metadata.schema_version != 2
        || config.execution_repository != *repo
        || metadata.execution_repository != *repo
        || run.head_branch != branch
        || !valid_segment(owner)
        || !valid_segment(name)
        || !valid_sha(&source.sha)
        || source.run_id == 0
        || source.run_attempt == 0
        || !config
            .credential_groups
            .values()
            .flat_map(|group| &group.owners)
            .any(|allowed| allowed.eq_ignore_ascii_case(owner))
    {
        return Err(StatusCode::FORBIDDEN);
    }
    if run.status == "completed" {
        let jobs: Jobs = relay
            .json(relay.read(&format!("{runs}/attempts/{attempt}/jobs"), &token))
            .await?;
        if jobs
            .jobs
            .iter()
            .any(|job| job.run_id != id || job.head_sha != *sha)
        {
            return Err(StatusCode::FORBIDDEN);
        }
    }
    let context = relay.context(&base, sha, &run.path, &token, name).await?;
    relay
        .publish(&source, Status::new(&source, &run, context))
        .await?;
    Ok(StatusCode::NO_CONTENT)
}
