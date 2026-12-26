mod auth;
mod report;
mod status;
#[cfg(test)]
mod tests;

use axum::{
    Router,
    routing::{get, post},
};
use jsonwebtoken::EncodingKey;
use report::Relay;
use std::{env, fs, sync::Arc, time::Duration};

fn router(relay: Relay) -> Router {
    Router::new()
        .route("/healthz", get(|| async { "ok" }))
        .route("/readyz", get(|| async { "ok" }))
        .route("/v1/report", post(report::handle))
        .with_state(Arc::new(relay))
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    tracing_subscriber::fmt::init();
    let key = match env::var("TSUGERU_APP_PRIVATE_KEY") {
        Ok(pem) => pem,
        Err(_) => fs::read_to_string(env::var("TSUGERU_APP_PRIVATE_KEY_FILE")?)?,
    };
    let relay = Relay {
        client: reqwest::Client::builder()
            .user_agent("kangumi-tsugeru")
            .timeout(Duration::from_secs(15))
            .redirect(reqwest::redirect::Policy::none())
            .build()?,
        api: "https://api.github.com".into(),
        jwks: "https://token.actions.githubusercontent.com/.well-known/jwks".into(),
        audience: env::var("TSUGERU_OIDC_AUDIENCE").unwrap_or_else(|_| "tsugeru-status".into()),
        allowed: env::var("TSUGERU_ALLOWED_EXECUTION_REPOS")?
            .split(',')
            .map(|repo| repo.trim().to_owned())
            .collect(),
        app_id: env::var("TSUGERU_APP_ID")?.parse()?,
        key: EncodingKey::from_rsa_pem(key.as_bytes())?,
        execution_token: env::var("TSUGERU_EXECUTION_TOKEN").ok(),
        keys: Default::default(),
        tokens: Default::default(),
    };
    let listener = tokio::net::TcpListener::bind("0.0.0.0:8080").await?;
    axum::serve(listener, router(relay)).await?;
    Ok(())
}
