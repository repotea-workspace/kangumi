use crate::report::{Relay, Result, upstream};
use axum::http::StatusCode;
use jsonwebtoken::{
    Algorithm, DecodingKey, Header, Validation, decode, decode_header, encode,
    get_current_timestamp, jwk::JwkSet,
};
use serde::Deserialize;
use serde_json::json;
use std::time::Instant;
use time::{OffsetDateTime, format_description::well_known::Rfc3339};

#[derive(Deserialize)]
struct Claims {
    repository: String,
    aud: String,
}

#[derive(Deserialize)]
struct Installation {
    id: u64,
}

#[derive(Deserialize)]
struct Access {
    token: String,
    expires_at: String,
}

impl Relay {
    pub async fn verify(&self, jwt: &str, repo: &str) -> Result<()> {
        let header = decode_header(jwt).map_err(|_| StatusCode::UNAUTHORIZED)?;
        if header.alg != Algorithm::RS256 {
            return Err(StatusCode::UNAUTHORIZED);
        }
        let kid = header.kid.ok_or(StatusCode::UNAUTHORIZED)?;
        let mut keys = self.keys.lock().await;
        if keys
            .as_ref()
            .is_none_or(|(at, set)| at.elapsed().as_secs() >= 3600 || set.find(&kid).is_none())
        {
            let set: JwkSet = self.json(self.client.get(&self.jwks)).await?;
            *keys = Some((Instant::now(), set));
        }
        let jwk = keys
            .as_ref()
            .and_then(|(_, set)| set.find(&kid))
            .ok_or(StatusCode::UNAUTHORIZED)?;
        let key = DecodingKey::from_jwk(jwk).map_err(|_| StatusCode::UNAUTHORIZED)?;
        drop(keys);
        let mut validation = Validation::new(Algorithm::RS256);
        validation.leeway = 0;
        validation.set_required_spec_claims(&["iss", "exp", "aud"]);
        validation.set_issuer(&["https://token.actions.githubusercontent.com"]);
        validation.set_audience(&[&self.audience]);
        let claims = decode::<Claims>(jwt, &key, &validation)
            .map_err(|_| StatusCode::UNAUTHORIZED)?
            .claims;
        if claims.aud != self.audience {
            return Err(StatusCode::UNAUTHORIZED);
        }
        if claims.repository != repo || !self.allowed.iter().any(|allowed| allowed == repo) {
            return Err(StatusCode::FORBIDDEN);
        }
        Ok(())
    }

    pub async fn token(&self, repo: &str) -> Result<String> {
        let mut tokens = self.tokens.lock().await;
        let now = get_current_timestamp();
        if let Some((token, expires)) = tokens.get(repo)
            && *expires >= now + 300
        {
            return Ok(token.clone());
        }
        let jwt = encode(
            &Header::new(Algorithm::RS256),
            &json!({"iss":self.app_id,"iat":now-60,"exp":now+540}),
            &self.key,
        )
        .map_err(upstream)?;
        let installation: Installation = self
            .json(
                self.client
                    .get(format!("{}/repos/{repo}/installation", self.api))
                    .bearer_auth(&jwt),
            )
            .await?;
        let access:Access = self.json(self.client.post(format!("{}/app/installations/{}/access_tokens",self.api,installation.id)).bearer_auth(jwt)
            .json(&json!({"repositories":[repo.split_once('/').ok_or(StatusCode::FORBIDDEN)?.1],"permissions":{"statuses":"write"}}))).await?;
        let expires = OffsetDateTime::parse(&access.expires_at, &Rfc3339)
            .map_err(upstream)?
            .unix_timestamp();
        tokens.insert(
            repo.into(),
            (access.token.clone(), expires.try_into().map_err(upstream)?),
        );
        Ok(access.token)
    }
}
