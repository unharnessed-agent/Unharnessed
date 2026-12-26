//! The refresh of a Codex Subscription credential (TS
//! `packages/ai/src/utils/oauth/openai-codex.ts`): the sign-in `ChatGPT`
//! had before [`super::chatgpt`], kept for those who are still signed in
//! with it. The credentials carry the TS shape (`access`, `refresh`,
//! `expires`, `accountId`) and persist under the provider id
//! `openai-codex`.

use super::CodexHttp;

/// The app registration the TS flow ships (TS `CLIENT_ID`).
pub const OPENAI_CODEX_CLIENT_ID: &str = "app_EMoamEEZ73f0CkXaXp7hrann";
/// TS `TOKEN_URL`.
const TOKEN_URL: &str = "https://auth.openai.com/oauth/token";
/// The refresh grant's tighter bound: the auth storage runs it under its
/// file lock, which a peer declares stale after 10 seconds — the request
/// must fit inside that window so a slow endpoint fails the refresh
/// (kept for a retry) instead of holding the lock past its staleness.
pub const REFRESH_TIMEOUT_MS: u64 = 8_000;

/// The credentials the flow returns and persists (TS `OAuthCredentials`
/// plus the codex provider's `accountId`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OAuthCredentials {
    pub access: String,
    pub refresh: String,
    /// Wall-clock epoch milliseconds (TS `Date.now() + expires_in * 1000`).
    pub expires: i64,
    pub account_id: String,
}

/// Refresh an expired credential (TS `refreshOpenAICodexToken`).
///
/// # Errors
///
/// Returns an error when the token refresh fails or the fresh access
/// token carries no account id.
pub async fn refresh_openai_codex_token(
    http: &dyn CodexHttp,
    refresh_token: &str,
) -> Result<OAuthCredentials, String> {
    let token = refresh_access_token(http, refresh_token).await?;
    let account_id = account_id_of(&token.access)?;
    Ok(OAuthCredentials {
        access: token.access,
        refresh: token.refresh,
        expires: token.expires,
        account_id,
    })
}

/// One token response (TS `TokenSuccess`).
struct TokenSuccess {
    access: String,
    refresh: String,
    expires: i64,
}

/// The account id the access token carries (TS `getAccountId`: the
/// `chatgpt_account_id` claim under the JWT auth claim path — the
/// provider's own extraction is the one owner).
fn account_id_of(access_token: &str) -> Result<String, String> {
    crate::providers::openai_codex_responses::request::extract_account_id(access_token)
        .map_err(|_| "Failed to extract accountId from token".to_string())
}

/// One token POST with an explicit request bound: a 2xx answer with the
/// three fields the flow requires.
async fn token_post_bounded(
    http: &dyn CodexHttp,
    params: &[(&str, &str)],
    label: &str,
    timeout_ms: u64,
) -> Result<TokenSuccess, String> {
    let body = url::form_urlencoded::Serializer::new(String::new())
        .extend_pairs(params.iter().map(|(key, value)| (*key, *value)))
        .finish();
    let response = http
        .post_form(TOKEN_URL, &body, timeout_ms)
        .await
        .map_err(|message| format!("OpenAI Codex token {label} error: {message}"))?;
    if !response.ok() {
        // TS falls back to `response.statusText` when the body is empty.
        let text = if response.body.is_empty() {
            format!("HTTP {}", response.status)
        } else {
            response.body.clone()
        };
        return Err(format!(
            "OpenAI Codex token {label} failed ({}): {text}",
            response.status
        ));
    }
    let json: serde_json::Value =
        serde_json::from_str(&response.body).map_err(|_| response.body.clone())?;
    let Some(access) = json
        .get("access_token")
        .and_then(serde_json::Value::as_str)
        .filter(|token| !token.is_empty())
    else {
        return Err(format!(
            "OpenAI Codex token {label} response missing fields: {json}"
        ));
    };
    let Some(refresh) = json
        .get("refresh_token")
        .and_then(serde_json::Value::as_str)
        .filter(|token| !token.is_empty())
    else {
        return Err(format!(
            "OpenAI Codex token {label} response missing fields: {json}"
        ));
    };
    let Some(expires_in) = json.get("expires_in").and_then(serde_json::Value::as_f64) else {
        return Err(format!(
            "OpenAI Codex token {label} response missing fields: {json}"
        ));
    };
    if !expires_in.is_finite() {
        // A NaN/`inf` lifetime is not a lifetime (TS's arithmetic yields
        // a never-expiring credential; the port refuses it as a broken
        // response instead).
        return Err(format!(
            "OpenAI Codex token {label} response missing fields: {json}"
        ));
    }
    // Epoch millis fit i64 for ~292 million years; the u128 duration's millis are the i64 convention here.
    #[allow(clippy::cast_possible_truncation)]
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(i64::MAX, |elapsed| elapsed.as_millis() as i64);
    // Saturating: an oversized `expires_in` cannot overflow the
    // epoch-millisecond sum (the worst case saturates at the never
    // until it refreshes).
    // The wire's expires_in is a second count read through JSON f64; i64 ms is the credentials' convention.
    #[allow(clippy::cast_possible_truncation)]
    let expires = now.saturating_add((expires_in * 1000.0) as i64);
    Ok(TokenSuccess {
        access: access.to_string(),
        refresh: refresh.to_string(),
        expires,
    })
}

/// TS `refreshAccessToken`: the refresh-token grant.
async fn refresh_access_token(
    http: &dyn CodexHttp,
    refresh_token: &str,
) -> Result<TokenSuccess, String> {
    token_post_bounded(
        http,
        &[
            ("grant_type", "refresh_token"),
            ("refresh_token", refresh_token),
            ("client_id", OPENAI_CODEX_CLIENT_ID),
        ],
        "refresh",
        REFRESH_TIMEOUT_MS,
    )
    .await
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::oauth::CodexHttpResponse;
    use base64::Engine as _;
    use serde_json::json;
    use std::future::Future;
    use std::pin::Pin;
    use std::sync::Mutex;

    fn base64url(bytes: &[u8]) -> String {
        base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(bytes)
    }

    /// A scripted transport: url -> response, recording every posted
    /// body. Unknown urls fail the request (the TS suite throws on
    /// unexpected fetches).
    struct ScriptedHttp {
        responses: std::collections::HashMap<String, CodexHttpResponse>,
        seen: Mutex<Vec<(String, String)>>,
    }

    impl ScriptedHttp {
        fn new(responses: Vec<(&str, u16, &str)>) -> Self {
            ScriptedHttp {
                responses: responses
                    .into_iter()
                    .map(|(url, status, body)| {
                        (
                            url.to_string(),
                            CodexHttpResponse {
                                status,
                                body: body.to_string(),
                            },
                        )
                    })
                    .collect(),
                seen: Mutex::new(Vec::new()),
            }
        }

        fn seen_bodies(&self, url: &str) -> Vec<String> {
            self.seen
                .lock()
                .unwrap()
                .iter()
                .filter(|(seen_url, _)| seen_url == url)
                .map(|(_, body)| body.clone())
                .collect()
        }
    }

    impl CodexHttp for ScriptedHttp {
        fn post_form<'a>(
            &'a self,
            url: &'a str,
            body: &'a str,
            _timeout_ms: u64,
        ) -> Pin<Box<dyn Future<Output = Result<CodexHttpResponse, String>> + Send + 'a>> {
            self.seen
                .lock()
                .unwrap()
                .push((url.to_string(), body.to_string()));
            let response = self.responses.get(url).cloned();
            Box::pin(async move { response.ok_or_else(|| format!("{url} was not scripted")) })
        }
    }

    /// One fake access token: a three-segment JWT whose payload carries
    /// the account id under the TS claim path (no signature — the flow
    /// never verifies one, like the TS `atob` decode).
    fn account_jwt(account_id: Option<&str>) -> String {
        let payload = match account_id {
            Some(account_id) => json!({
                "https://api.openai.com/auth": {"chatgpt_account_id": account_id}
            }),
            None => json!({"sub": "someone"}),
        };
        let segment =
            |value: serde_json::Value| base64url(serde_json::to_string(&value).unwrap().as_bytes());
        format!(
            "{}.{}.not-a-signature",
            segment(json!({"alg": "RS256"})),
            segment(payload)
        )
    }

    fn token_body(access: &str) -> String {
        json!({
            "access_token": access,
            "refresh_token": "r-1",
            "expires_in": 3600,
        })
        .to_string()
    }

    /// The scripted token endpoint: one answer for the whole flow.
    fn token_http(access: &str) -> ScriptedHttp {
        ScriptedHttp::new(vec![(TOKEN_URL, 200, &token_body(access))])
    }

    fn first_param(body: &str, name: &str) -> String {
        url::form_urlencoded::parse(body.as_bytes())
            .find(|(key, _)| key == name)
            .map(|(_, value)| value.to_string())
            .unwrap_or_default()
    }

    #[tokio::test]
    async fn the_refresh_body_matches_the_ts_grant() {
        let http = token_http(&account_jwt(Some("acct-1")));
        let credentials = refresh_openai_codex_token(&http, "r-old").await.unwrap();
        assert_eq!(credentials.account_id, "acct-1");
        assert_eq!(credentials.access, account_jwt(Some("acct-1")));
        let body = &http.seen_bodies(TOKEN_URL)[0];
        assert_eq!(first_param(body, "grant_type"), "refresh_token");
        assert_eq!(first_param(body, "refresh_token"), "r-old");
        assert_eq!(first_param(body, "client_id"), OPENAI_CODEX_CLIENT_ID);
    }

    #[tokio::test]
    async fn a_failed_refresh_surfaces_the_ts_message() {
        let http = ScriptedHttp::new(vec![(TOKEN_URL, 401, "expired")]);
        let error = refresh_openai_codex_token(&http, "r-old")
            .await
            .unwrap_err();
        assert_eq!(error, "OpenAI Codex token refresh failed (401): expired");
    }

    #[tokio::test]
    async fn an_unreachable_token_endpoint_surfaces_a_transport_error() {
        // Nothing scripted: the transport fails the request (the
        // scripted stand-in for the request timeout).
        let http = ScriptedHttp::new(Vec::new());
        let error = refresh_openai_codex_token(&http, "r-old")
            .await
            .unwrap_err();
        assert!(
            error.starts_with("OpenAI Codex token refresh error:"),
            "{error}"
        );
    }
}
