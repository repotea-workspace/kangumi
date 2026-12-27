use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;

#[derive(Deserialize)]
pub struct Source {
    pub repository: String,
    pub sha: String,
    pub ref_type: String,
    pub ref_name: String,
    pub run_id: u64,
    pub run_attempt: u64,
}

#[derive(Deserialize)]
pub struct Repository {
    pub full_name: String,
}

#[derive(Deserialize)]
pub struct Run {
    pub id: u64,
    pub run_attempt: u64,
    pub head_sha: String,
    pub head_branch: String,
    pub event: String,
    pub path: String,
    pub repository: Repository,
    pub head_repository: Repository,
    pub status: String,
    pub conclusion: Option<String>,
}

#[derive(Serialize, Deserialize, PartialEq)]
pub struct Status {
    pub context: String,
    pub state: String,
    pub description: Option<String>,
    pub target_url: Option<String>,
}

impl Status {
    pub fn new(source: &Source, run: &Run, context: String) -> Self {
        let (state, result) = if run.status != "completed" {
            ("pending", "Running".to_owned())
        } else if run.conclusion.as_deref() == Some("success") {
            ("success", "Passed".to_owned())
        } else {
            (
                "failure",
                format!(
                    "Failed ({})",
                    run.conclusion
                        .as_deref()
                        .filter(|s| !s.is_empty())
                        .unwrap_or("unknown")
                ),
            )
        };
        let text = format!(
            "{result} on {} · {}",
            run.repository.full_name, source.ref_name
        );
        let generation = format!(" (#{}.{})", source.run_id, source.run_attempt);
        Self {
            context,
            state: state.into(),
            description: Some(
                text.chars()
                    .take(140 - generation.len())
                    .collect::<String>()
                    + &generation,
            ),
            target_url: Some(format!(
                "https://github.com/{}/actions/runs/{}",
                run.repository.full_name, run.id
            )),
        }
    }

    pub fn generation(&self) -> Option<(u64, u64)> {
        let text = self.description.as_ref()?;
        let (id, attempt) = if let Some(legacy) = text
            .strip_prefix("Source run ")
            .or_else(|| text.strip_prefix("Dynamic dispatch: source run "))
        {
            let (id, attempt) = legacy.split_once(", attempt ")?;
            (id, attempt.split(':').next()?)
        } else {
            text.strip_suffix(')')?
                .rsplit_once("(#")?
                .1
                .split_once('.')?
        };
        Some((id.parse().ok()?, attempt.parse().ok()?))
    }
}

pub fn workflow_name(path: &str, raw: &str) -> String {
    yaml_serde::from_str::<yaml_serde::Value>(raw)
        .ok()
        .and_then(|doc| {
            doc.get("name")?
                .as_str()
                .map(|name| name.split_whitespace().collect::<Vec<_>>().join(" "))
        })
        .filter(|name| !name.is_empty())
        .unwrap_or_else(|| path.rsplit('/').next().unwrap().into())
}

fn suffix(prefix: &str, tail: &str) -> String {
    prefix.chars().take(100 - tail.len()).collect::<String>() + tail
}

pub fn contexts(mut names: BTreeMap<String, String>, repository: &str) -> BTreeMap<String, String> {
    let prefix = format!("[{repository}] ");
    for name in names.values_mut() {
        if name
            .get(..prefix.len())
            .is_some_and(|start| start.eq_ignore_ascii_case(&prefix))
        {
            name.drain(..prefix.len());
        }
    }
    let mut labels = BTreeMap::new();
    for (path, name) in &names {
        let mut label = format!("dynamic / {name}");
        if name.eq_ignore_ascii_case("dispatch")
            || names
                .values()
                .filter(|other| other.to_lowercase() == name.to_lowercase())
                .count()
                > 1
        {
            label.push_str(&format!(" ({})", path.rsplit('/').next().unwrap()));
        }
        labels.insert(path.clone(), label);
    }
    let mut result = labels.clone();
    for label in result.values_mut() {
        if label.chars().count() > 100 {
            *label = suffix(
                label,
                &format!("-{:.12}", format!("{:x}", Sha256::digest(label.as_bytes()))),
            );
        }
    }
    for length in [12, 64] {
        let previous = result.clone();
        for (path, context) in &mut result {
            if previous
                .values()
                .filter(|other| other.to_lowercase() == context.to_lowercase())
                .count()
                > 1
            {
                let digest = format!("{:x}", Sha256::digest(path.as_bytes()));
                *context = suffix(&labels[path], &format!(" [{}]", &digest[..length]));
            }
        }
    }
    result
}
