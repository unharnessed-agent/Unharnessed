//! `SessionEngine` assembly: build a running agent session from a config.
//! This is the facade uh-cli/uh-daemon call — the Rust equivalent of the
//! `createAgentSession` wiring: resources, prompt, model, tools, loop, and
//! persistence. The session subscribes persistence listeners on the caller's
//! reactor, so `create_session` is async.

use std::path::PathBuf;
use std::sync::Arc;

use uh_agent::agent::{Agent, AgentInitialState, AgentOptions};
use uh_agent::stream::StreamFn;
use uh_agent::types::{Model, ThinkingLevel};

use crate::resources::{load_resources, ResourceLoaderOptions};
use crate::session::manager::SessionManager;
use crate::skills::PromptTemplate;

use super::{AgentSession, PromptOptions, PromptOutcome};

/// Everything needed to assemble a session.
#[derive(Default)]
pub struct SessionEngineConfig {
    pub cwd: PathBuf,
    pub agent_dir: PathBuf,
    /// Resolved model (registry output).
    pub model: Option<Model>,
    /// Thinking level for the session.
    pub thinking_level: Option<ThinkingLevel>,
    /// Provider seam for the loop (required; wire a real provider here).
    pub stream_fn: Option<StreamFn>,
    /// Pre-bridged loop tools (bash/edit/ipython).
    pub tools: Vec<Arc<dyn uh_agent::types::AgentTool>>,
    /// Override the default system prompt.
    pub custom_system_prompt: Option<String>,
    /// Prompt guideline bullets.
    pub prompt_guidelines: Vec<String>,
    /// Enabled generic MCP server names.
    pub generic_mcp_servers: Vec<String>,
    /// Session persistence (in-memory when None).
    pub session_manager: Option<SessionManager>,
    /// Extra kernel host-request handlers (e.g. the daemon's message/observe
    /// bridges), merged over the built-in goal registrations.
    pub extra_host_handlers: Option<crate::kernel::shared::HostRequestHandlers>,
    /// Extra skill paths.
    pub additional_skill_paths: Vec<String>,
    /// Extra prompt-template paths.
    pub additional_prompt_paths: Vec<String>,
    /// Force-exclude patterns for built-in skills (e.g. unauthenticated
    /// integrations); the MCP manager seam.
    pub extra_builtin_skill_overrides: Vec<String>,
    /// The full registry model (input modalities for `model.info`); the
    /// engine derives minimal facts from `model` when absent.
    pub model_info: Option<uh_types::ai::Model>,
    /// The embedding's queued-goal-context purge (TS
    /// `_clearQueuedGoalContexts`, invoked at the pause/clear/start command
    /// sites and after a kernel `goal.complete` settles the goal): the
    /// daemon worker's queue purge.
    pub queued_goal_context_purge: Option<super::runtime::QueuedGoalContextPurge>,
    /// TS `_steeringStopPending` (the session's `shouldStopAfterTurn`/
    /// `shouldStopBeforeTurn` hooks): `true` while steering-lane session
    /// actions are queued or mid-selection, so the running turn stops at
    /// the next turn boundary and the queued steer delivers as the next
    /// input (TS agent-session.ts's `_steeringStopPending`; the follow-up
    /// lane never stops the run — `when_run_idle` waits for the settle).
    pub queued_steering_probe: Option<std::sync::Arc<dyn Fn() -> bool + Send + Sync>>,
    /// The session's queue delivery modes (TS `sdk.ts` passes
    /// `settingsManager.getSteeringMode()`/`getFollowUpMode()` into the
    /// Agent): the agent's steering/follow-up queues drain per the mode
    /// at the loop boundary. `None` keeps the TS default
    /// ("one-at-a-time").
    pub steering_mode: Option<uh_agent::agent::QueueMode>,
    pub follow_up_mode: Option<uh_agent::agent::QueueMode>,
    /// Boot the session's kernel in the background at creation (TS
    /// `prewarmIpythonKernel` from `createDefaultRuntimeFactory`): a
    /// session whose `ipython` tool is active starts its kernel without
    /// waiting for the first tool call. Boot failures are swallowed (they
    /// surface on the next `ensure()`), and the lazy first-call start
    /// stays intact.
    pub prewarm_ipython_kernel: Option<bool>,
    /// Fires when the session kernel's last live background `bash()`
    /// handle settles (its activity track empties or the kernel tears
    /// down): TS `AgentSession` wires its owed-continuation resume pair
    /// here. `None` (embeddings without continuations) installs nothing.
    pub on_background_work_settled: Option<crate::kernel::shared::BackgroundWorkSettledCallback>,
    /// An externally owned MCP manager (the daemon worker's session store):
    /// the engine adopts it instead of building its own, so ACP-admitted
    /// servers reach the prompt's MCP gating through the same store the
    /// `replace_acp_mcp_servers` command writes.
    pub mcp_manager: Option<std::sync::Arc<std::sync::Mutex<crate::mcp::McpManager>>>,
    /// The image-model routing host seam (TS agent-session's settings +
    /// registry reads at dispatch): the headless surfaces install theirs;
    /// the daemon worker stays `None` because its turn dispatch owns
    /// routing (its queued lanes re-dispatch every batch).
    pub image_model_router: Option<super::image_model_routing::ImageModelRouter>,
}

/// An assembled, running session.
pub struct SessionEngine {
    pub session: AgentSession,
    pub skills: Vec<crate::skills::Skill>,
    /// `enableSkillCommands`: `/skill:<name>` expands into the skill.
    pub skill_commands: bool,
    /// Skill-loading diagnostics (TS `getSkills().diagnostics`; the
    /// connection resource snapshot surfaces them).
    pub skill_diagnostics: Vec<crate::skills::ResourceDiagnostic>,
    pub prompt_templates: Vec<PromptTemplate>,
    pub agents_files: Vec<crate::resources::ContextFile>,
    pub system_prompt: String,
    /// The session's goal driver: the same instance the kernel `goal.*`
    /// host handlers reach, so `/goal` and `goal.complete()` in the kernel
    /// observe one state machine.
    pub goal_driver: std::sync::Arc<tokio::sync::Mutex<super::goal_driver::GoalDriver>>,
    /// The embedding's queued-goal-context purge (TS
    /// `_clearQueuedGoalContexts`): the session-command surfaces
    /// (`/goal` pause/clear/start) and the kernel's `goal.complete`
    /// withdraw queued goal-context turns through it. `None` when the
    /// embedding owns no queue (the in-session engines).
    pub queued_goal_context_purge: Option<super::runtime::QueuedGoalContextPurge>,
    /// The session's MCP manager: host-side auth gating and the source the
    /// `mcp.*` kernel host handlers (config/refresh) resolve against. The
    /// daemon's `replace_acp_mcp_servers` wire command reaches it through
    /// this field (shared handle: the daemon worker and the engine gate
    /// prompts through one store).
    pub mcp_manager: std::sync::Arc<std::sync::Mutex<crate::mcp::McpManager>>,
    /// The turn-boundary request surface (the `model.info` host request).
    pub turn_boundary: std::sync::Arc<super::turn_boundary::TurnBoundaryRequests>,
    /// The session's kernel provisioner. The engine is the STRONG owner on
    /// purpose: the `ipython` tool on the agent and the compaction
    /// kernel-state probe on the session hold weak references, because the
    /// kernel's host handlers reach back into the session (goal state,
    /// turn-boundary requests) — a strong edge anywhere on that return path
    /// loops the graph and keeps a dropped session's kernel process alive
    /// until the process exits.
    pub(crate) provisioner: std::sync::Arc<crate::kernel::provisioner::IpythonKernelProvisioner>,
    /// The deferred wakes of the idle session (detached `bash()`
    /// completions, a quota park, the goal backoff): the in-process
    /// hosts drain them through [`SessionEngine::next_wake`].
    pub(crate) wakes: std::sync::Arc<super::wakes::SessionWakes>,
}

/// Resolve the MCP gating the prompt needs: the enabled persistent generic
/// servers (prompt `mcp` guidance).
async fn mcp_gating(
    settings: &crate::settings::SettingsManager,
    agent_dir: std::path::PathBuf,
) -> anyhow::Result<(Vec<String>, crate::mcp::McpManager)> {
    let user_servers = settings
        .settings()
        .mcp_servers
        .clone()
        .unwrap_or_default()
        .into_iter()
        .filter_map(|(server, config)| {
            serde_json::from_value(config)
                .ok()
                .map(|parsed| (server, parsed))
        })
        .collect::<std::collections::HashMap<String, crate::mcp::McpServerConfig>>();
    // The MCP manager snapshots auth with a blocking lock; run it off the
    // async runtime (session construction is async). The manager stays
    // alive on the session: it is the source for the `mcp.*` host
    // requests the kernel sends while serving generic MCP servers.
    tokio::task::spawn_blocking(move || mcp_gating_blocking(user_servers, &agent_dir))
        .await
        .map_err(|error| anyhow::anyhow!("MCP gating task failed: {error}"))
}

fn mcp_gating_blocking(
    user_servers: std::collections::HashMap<String, crate::mcp::McpServerConfig>,
    agent_dir: &std::path::Path,
) -> (Vec<String>, crate::mcp::McpManager) {
    crate::mcp::McpManager::prompt_gating(user_servers, agent_dir)
}

/// Assemble a session: load resources, build the system prompt, and start the
/// loop with persistence wiring.
///
/// # Errors
///
/// Returns an error when the MCP gating task fails, when the session
/// resources cannot be resolved or loaded, or when the runtime bootstrap
/// fails.
pub async fn create_session(mut config: SessionEngineConfig) -> anyhow::Result<SessionEngine> {
    let cwd = config.cwd.clone();
    // Session persistence first: the conversation-log path and the resume
    // context both come from the session manager (TS `_rebuildSystemPrompt`
    // reads `sessionManager.getSessionFile()`).
    let session_manager = config
        .session_manager
        .unwrap_or_else(|| SessionManager::in_memory(&cwd));
    let conversation_log = session_manager
        .get_session_file()
        .map(|path| path.display().to_string());
    let wiring = super::runtime_wiring::wire_session_runtime(
        session_manager,
        config.queued_goal_context_purge.clone(),
    );

    let settings = crate::settings::SettingsManager::create(&cwd, &config.agent_dir);
    let service_tier_preference = settings.get_default_service_tier();
    // Captured before `settings` moves into the resource loader.
    let compaction_settings = settings.settings().compaction.clone().unwrap_or_default();
    // The instructions per model, read once: a change waits for the next
    // session, a model switch in this one picks from these.
    let model_instructions = settings
        .settings()
        .model_instructions
        .clone()
        .unwrap_or_default();
    // Request timing (TS #2462): the settings half of the flag is read once
    // here — `settings` moves into the resource loader below and its merged
    // snapshot is fixed for the session anyway — while the `UNHARNESSED_REQUEST_TIMING`
    // env half stays live inside the wrappers' per-request check.
    let request_timing_settings = settings.get_request_timing();
    // `pythonCellTimeoutMs`: how long an ipython call waits for its cell.
    let python_cell_timeout_ms = settings.get_python_cell_timeout_ms();
    // `enableSkillCommands`: whether `/skill:<name>` expands (read once,
    // like the skills it expands against).
    let skill_commands = settings.get_enable_skill_commands();
    let (mcp_generic_servers, built_manager) =
        mcp_gating(&settings, config.agent_dir.clone()).await?;
    let mcp_manager = config
        .mcp_manager
        .take()
        .unwrap_or_else(|| std::sync::Arc::new(std::sync::Mutex::new(built_manager)));
    let extra_builtin_skill_overrides = config.extra_builtin_skill_overrides.clone();
    let mut generic_mcp_servers = config.generic_mcp_servers.clone();
    for server in mcp_generic_servers {
        if !generic_mcp_servers.contains(&server) {
            generic_mcp_servers.push(server);
        }
    }
    let resources = load_resources(ResourceLoaderOptions {
        cwd: cwd.clone(),
        agent_dir: config.agent_dir.clone(),
        settings: Some(settings),
        extra_builtin_skill_overrides,
        additional_skill_paths: config.additional_skill_paths.clone(),
        additional_prompt_paths: config.additional_prompt_paths.clone(),
        no_skills: false,
        no_prompt_templates: false,
        no_context_files: false,
        system_prompt: config.custom_system_prompt.clone(),
        ..Default::default()
    });

    let model = config
        .model
        .ok_or_else(|| anyhow::anyhow!("a resolved model is required"))?;
    let stream_fn = config
        .stream_fn
        .ok_or_else(|| anyhow::anyhow!("a provider stream_fn is required"))?;
    // `model.info` facts, captured before the model moves into the loop.
    let hears = uh_types::ai::takes_audio_input(&model.provider, &model.api, &model.id);
    let model_info = match config.model_info.clone() {
        Some(full) => super::turn_boundary::ModelInfo {
            id: full.id,
            provider: full.provider,
            input: full.input,
        },
        None => super::turn_boundary::ModelInfo {
            id: model.id.clone(),
            provider: model.provider.clone(),
            input: Vec::new(),
        },
    };

    // The runtime wiring: goal host handlers ride the kernel
    // provisioner, and the agent gains the `ipython` tool backed by that
    // kernel (unless the caller supplied one).
    let python_skills = super::runtime_wiring::kernel_python_skills(&resources.skills);
    let session_id = wiring.session.lock().await.get_session_id().to_string();
    let mut handlers = wiring.handlers.clone();
    if let Some(extra) = config.extra_host_handlers.clone() {
        handlers.merge(extra);
    }
    // The `mcp.*` host requests (config/refresh/begin_login) the kernel's
    // generic MCP registry sends while listing or calling generic servers.
    // The registration takes the shared manager: the
    // inventory handler (list_connections) serves live views per request.
    crate::mcp::McpManager::register_host_handlers(&mcp_manager, &mut handlers);
    // The turn-boundary surface: `model.info`.
    let turn_boundary = Arc::new(super::turn_boundary::TurnBoundaryRequests::new());
    turn_boundary.register_model_info_handler(&mut handlers, model_info.clone());
    turn_boundary.set_hears(hears);
    // The detached `bash()` completions (`bash.completed`/`bash.consumed`)
    // queue the wakes the idle host delivers.
    let wakes = Arc::new(super::wakes::SessionWakes::default());
    super::wakes::SessionWakes::register_host_handlers(&wakes, &mut handlers);
    // The session's artifact dir (TS `getSessionArtifactDir`), where the
    // kernel snapshot lives.
    let session_artifact_dir: Option<PathBuf> =
        wiring.session.lock().await.get_session_artifact_dir();
    // Kernel namespace snapshots (TS `_ipythonKernelSnapshotDir`): the
    // provisioner saves the Python namespace to the session's artifact
    // dir (a debounced flush after successful executions plus a final
    // flush on dispose) and revives it on the next boot of the same
    // session, so a resumed session continues where it left off. The
    // `hasSnapshot` probe (TS `existsSync(snapshotPathIn(dir))`) drives
    // the resume prewarm below.
    let has_snapshot = session_artifact_dir
        .as_ref()
        .is_some_and(|dir| crate::kernel::state_snapshot::snapshot_path_in(dir).exists());
    // The boot-notice mailbox (TS `deliverAs: "nextTurn"`): a boot's
    // `onRestore`/`onUnavailableSkills` fires from a background task that
    // can settle before the AgentSession exists (the resume prewarm starts
    // at build), so the rows park in a mailbox the session adopts once
    // constructed and shares afterwards.
    let boot_notice_rows = std::sync::Arc::new(std::sync::Mutex::new(Vec::<
        uh_types::session::CustomMessage,
    >::new()));
    let on_restore = {
        let boot_notice_rows = std::sync::Arc::clone(&boot_notice_rows);
        Some(std::sync::Arc::new(
            move |result: &crate::kernel::state_snapshot::RestoreResult| {
                // TS `_onIpythonStateRestored`: the notice only fires
                // for a genuine revive (the provisioner suppresses the
                // callback when no snapshot existed), and it rides the
                // next admitted turn ahead of its prompt.
                let row = super::state_restore_notice::notice_message(result);
                boot_notice_rows
                    .lock()
                    .unwrap_or_else(std::sync::PoisonError::into_inner)
                    .push(row);
            },
        ) as crate::kernel::provisioner::RestoreCallback)
    };
    let on_unavailable_skills = {
        let boot_notice_rows = std::sync::Arc::clone(&boot_notice_rows);
        Some(std::sync::Arc::new(
            move |errors: &crate::kernel::bootstrap::UnavailablePythonSkills| {
                // TS `_onPythonSkillsUnavailable` (PR #2381): the broken
                // skills and their import errors ride the next admitted
                // turn, so the model learns before its first call
                // instead of from the placeholder's error.
                let row = super::skills_unavailable_notice::notice_message(errors);
                boot_notice_rows
                    .lock()
                    .unwrap_or_else(std::sync::PoisonError::into_inner)
                    .push(row);
            },
        )
            as crate::kernel::provisioner::UnavailableSkillsCallback)
    };
    let provisioner = super::runtime_wiring::kernel_provisioner(
        session_id.clone(),
        handlers,
        python_skills,
        cwd.clone(),
        &config.agent_dir,
        session_artifact_dir,
        on_restore,
        Some(background_work_settled(
            &wakes,
            config.on_background_work_settled.clone(),
        )),
        on_unavailable_skills,
        python_cell_timeout_ms,
    );
    // A cell that ends in the background wakes an idle session with its report.
    {
        let wakes = Arc::clone(&wakes);
        provisioner.set_background_cell_listener(Some(Arc::new(move || wakes.poke())));
    }
    // A resumed conversation already shows cell numbers: a kernel of this
    // session numbers its cells after them, even when the snapshot it
    // revives is older than the last results (a crash before the snapshot).
    if let Some(cell) =
        super::runtime_wiring::last_cell_shown(wiring.session.lock().await.retained_entries())
    {
        provisioner.note_cell(cell);
    }
    let mut tools = config.tools.clone();
    if !tools.iter().any(|tool| tool.name() == "ipython") {
        let definition = crate::tools::ipython::create_ipython_tool_definition(
            &cwd.to_string_lossy(),
            super::runtime_wiring::ipython_tool_options(provisioner.clone()),
        );
        tools.push(Arc::new(
            crate::session_engine::tool_bridge::ToolDefinitionBridge::new(definition),
        ));
    }
    let active_tool_names: Vec<String> = tools.iter().map(|tool| tool.name().to_string()).collect();

    // The TS prewarm (agent-session.ts `_buildRuntime`, behind
    // `createDefaultRuntimeFactory`'s `prewarmIpythonKernel: true`): the
    // session boots its kernel in the background once the tool registry
    // shows `ipython` active. The TS `hasSnapshot` arm ORs in: a resumed
    // session whose artifact dir carries a kernel snapshot prewarms even
    // when the config flag is off, so its namespace revives before the first
    // turn and the `ipython_state_restored` notice lands ahead of it.
    // Failures are swallowed there and surface on the next `ensure()`, and
    // an already-started kernel short-circuits it, so the lazy first-call
    // start stays the fallback.
    let prewarm_configured = config.prewarm_ipython_kernel.unwrap_or(false);
    if (prewarm_configured || has_snapshot)
        && active_tool_names.iter().any(|name| name == "ipython")
    {
        provisioner.prewarm();
    }

    let prompt_guidelines = config.prompt_guidelines.clone();

    // The prompt for a model: its `provider/id` selector picks its
    // instructions, its image input the image-input line. The session
    // builds it again for the model it switches to.
    let prompt_for: super::SystemPromptFor = {
        let custom_prompt = resources.system_prompt.clone();
        let cwd = cwd.display().to_string();
        let messages_path = conversation_log.clone();
        let context_files: Vec<(String, String)> = resources
            .agents_files
            .iter()
            .map(|file| (file.path.display().to_string(), file.content.clone()))
            .collect();
        let skills = resources.skills.clone();
        let active_tool_names = active_tool_names.clone();
        let shells = crate::platform::KernelShells::resolve();
        Arc::new(move |model: &str, vision_capable: bool, hears: bool| {
            crate::prompts::system_prompt::build_system_prompt(
                &crate::prompts::system_prompt::BuildSystemPromptOptions {
                    custom_prompt: custom_prompt.clone(),
                    model: Some(model),
                    model_instructions: &model_instructions,
                    vision_capable: Some(vision_capable),
                    hears,
                    shells: Some(shells.clone()),
                    cwd: cwd.clone(),
                    messages_path: messages_path.clone(),
                    context_files: context_files.clone(),
                    skills: skills.clone(),
                    selected_tools: Some(
                        active_tool_names
                            .iter()
                            .map(String::as_str)
                            .collect::<Vec<_>>(),
                    ),
                    generic_mcp_servers: generic_mcp_servers.clone(),
                    prompt_guidelines: Some(prompt_guidelines.clone()),
                },
            )
        })
    };
    // Captured before `model_info` moves into the turn-boundary handler.
    let system_prompt = prompt_for(
        &format!("{}/{}", model_info.provider, model_info.id),
        model_info.input.contains(&uh_types::ai::ModelInput::Image),
        hears,
    );

    // sdk.ts `createAgentSession` parity: a session manager that already
    // holds messages is a resume — the loop starts from the persisted
    // context. Fresh sessions record the creation prefix (model_change +
    // thinking_level_change + service_tier_change); resumed sessions record
    // the thinking level and service tier only when no earlier entry set
    // them.
    let (existing_messages, has_thinking_entry, has_service_tier_entry) = {
        let session = wiring.session.lock().await;
        let messages = super::compact_session::rebuilt_context_after_compaction(&session);
        let has_thinking_entry = session.has_thinking_level();
        let has_service_tier_entry = session.has_service_tier();
        (messages, has_thinking_entry, has_service_tier_entry)
    };
    let thinking_level = config.thinking_level.unwrap_or(ThinkingLevel::Off);
    {
        let mut session = wiring.session.lock().await;
        if existing_messages.is_empty() {
            session.append_model_change(&model.provider, &model.id)?;
            session.append_thinking_level_change(&format!("{thinking_level:?}").to_lowercase())?;
        } else if !has_thinking_entry {
            session.append_thinking_level_change(&format!("{thinking_level:?}").to_lowercase())?;
        }
        if existing_messages.is_empty() || !has_service_tier_entry {
            session.append_service_tier_change(Some(service_tier_preference))?;
        }
    }
    // The loop consumes agent-side messages; session entries cross through
    // the shared wire shape (same conversion the compaction rebuild uses).
    let initial_messages = if existing_messages.is_empty() {
        None
    } else {
        Some(
            existing_messages
                .into_iter()
                .filter_map(|message| {
                    let value = serde_json::to_value(&message).ok()?;
                    serde_json::from_value(value).ok()
                })
                .collect(),
        )
    };

    // Request timing (TS #2462, `sdk.ts` `requestTimingEnabled` + the
    // instrumented seams): one wiring per session owns the flag probe, the
    // JSONL log, and the prompt-build correlation state. The wrappers pass
    // straight through while the flag is off — no timestamps, no payload
    // serialization, no entries.
    let request_timing_wiring = std::sync::Arc::new(
        super::request_timing::RequestTimingWiring::new(
            std::sync::Arc::new(move || {
                super::request_timing::is_request_timing_enabled(request_timing_settings)
            }),
            super::request_timing::RequestTimingLog::new(&config.agent_dir),
        )
        // The outbound body capture rides the same flag: while request
        // timing is on, every session — the daemon workers' included,
        // this is the one build path they all share — records each
        // request's final outbound body.
        .with_payload_capture(super::request_timing::RequestPayloadCapture::new(
            &config.agent_dir,
        )),
    );
    let agent = Agent::new(AgentOptions {
        initial_state: AgentInitialState {
            system_prompt: Some(system_prompt.clone()),
            model: Some(model),
            thinking_level: Some(thinking_level),
            tools: Some(tools),
            messages: initial_messages,
        },
        stream_fn: Some(super::request_timing::instrument_stream_fn(
            std::sync::Arc::clone(&request_timing_wiring),
            stream_fn,
        )),
        // The session conversion rules apply at the loop's LLM boundary
        // (TS `convertToLlm`): bookkeeping custom rows drop, everything
        // else becomes a user turn.
        convert_to_llm: Some(super::request_timing::instrument_convert_to_llm(
            std::sync::Arc::clone(&request_timing_wiring),
            super::messages::engine_convert_to_llm(),
        )),
        // TS wires the instrumented `transformContext` seam over the
        // session context transform; the Rust engine wires no transform,
        // so the instrumented seam wraps a pass-through that exists
        // to mark the turn's dispatch moment. Always wired like TS — the
        // wrapper's own per-request check keeps the disabled path free of
        // timestamps and entries, and a flag flipped on mid-session still
        // gets its dispatch timestamp.
        transform_context: Some(super::request_timing::instrument_transform_context(
            std::sync::Arc::clone(&request_timing_wiring),
            super::request_timing::pass_through_transform(),
        )),
        // TS `_steeringStopPending`: both the after-turn and the
        // before-turn hooks consult the same probe (a queued steer stops
        // the run at the boundary; the pump delivers it next). The
        // after-turn hook is the session's (see `install_stop_after_turn`).
        should_stop_before_turn: config.queued_steering_probe.clone(),
        // A response the provider cut at the output limit goes on: this row
        // asks the model to (a durable row like any the loop admits).
        output_limit_message: Some(Arc::new(|| {
            super::session_message_to_loop(&uh_types::session::AgentMessage::Custom(
                super::messages::create_output_limit_message(),
            ))
        })),
        // TS `sdk.ts`: the Agent's steering/follow-up queues drain per
        // the session's configured modes (default "one-at-a-time").
        steering_mode: config.steering_mode,
        follow_up_mode: config.follow_up_mode,
        // TS `sdk.ts` `sessionId`: the providers key their prompt cache on
        // it (OpenAI/Codex `prompt_cache_key`, the Codex `session_id`
        // header and its per-session WebSocket reuse).
        session_id: Some(session_id),
        ..Default::default()
    });

    let agent = Arc::new(agent);
    // A message steered into the running turn ends a call's wait on a long
    // cell (the cell keeps running; its result comes later), so the turn
    // takes the message now instead of after the cell.
    {
        let weak = Arc::downgrade(&agent);
        let wake = crate::kernel::cell_wake::CellWake::new(Some(Arc::new(move || {
            weak.upgrade()
                .is_some_and(|agent| agent.has_queued_steering())
        })));
        let notify = wake.clone();
        agent.set_steer_listener(Some(Arc::new(move || notify.request())));
        provisioner.set_cell_wake(Some(wake));
    }
    let mut session = AgentSession::from_session_arc(
        agent.clone(),
        wiring.session.clone(),
        resources.prompts.clone(),
    )
    .await?;
    session.set_live_model(config.model_info.clone());
    session.install_stop_after_turn(config.queued_steering_probe.take());
    // Every compaction path reads the session's resolved compaction
    // settings (TS `getCompactionSettings`).
    session.set_compaction_settings(crate::session_engine::compaction::CompactionSettings {
        enabled: compaction_settings.enabled.unwrap_or(true),
        reserve_tokens: compaction_settings
            .reserve_tokens
            .unwrap_or(crate::session_engine::compaction::DEFAULT_RESERVE_TOKENS),
        keep_recent_tokens: compaction_settings
            .keep_recent_tokens
            .unwrap_or(crate::session_engine::compaction::DEFAULT_KEEP_RECENT_TOKENS),
    });
    // TS #2411: the session's summarizer passes (compaction summaries;
    // branch summaries route through the same context at the daemon seam)
    // resolve their model through the `auxiliaryModel` setting with the
    // session model as fallback, so their one-off prompts stay off the
    // session's prompt-cache prefix.
    session.set_auxiliary_model_context(
        crate::session_engine::auxiliary_model::AuxiliaryModelContext {
            cwd,
            agent_dir: config.agent_dir.clone(),
        },
    );
    // The kernel-state probe behind the post-compaction `ipython_state`
    // notice (TS `AgentSession._ipythonKernelProvisioner`): the engine's
    // provisioner is the session's kernel whether it added the `ipython`
    // tool itself or the caller supplied one backed by this provisioner.
    // A provisioner whose kernel never started reports no running kernel,
    // so the notice stays dormant until a kernel exists. The probe holds a
    // WEAK reference: the engine owns the provisioner (the session is part
    // of the graph the kernel's host handlers reach, so a strong edge here
    // would loop the graph and pin a dropped session's kernel).
    let kernel_state_probe: std::sync::Arc<
        dyn crate::session_engine::ipython_state::CompactionKernelProbe,
    > = std::sync::Arc::new(crate::session_engine::ipython_state::EngineOwnedProbe::new(
        std::sync::Arc::downgrade(&provisioner),
    ));
    session.set_kernel_state_probe(Some(kernel_state_probe));
    // The skill inventory `/skill:<name>` submissions expand against (TS
    // reads the resource loader at expansion time; the session snapshots
    // the engine's loaded list). None while `enableSkillCommands` is off:
    // the text then reaches the model as typed.
    session.set_skills(if skill_commands {
        resources.skills.clone()
    } else {
        Vec::new()
    });
    // The embedding's image-model routing seam (the headless surfaces
    // install theirs; the daemon worker's turn dispatch owns routing).
    session.set_image_model_router(config.image_model_router.clone());
    session.set_system_prompt_for(Some(prompt_for));
    // The armed image route never outlives the run that armed it (TS
    // `_clearModelOverrideWhenIdle`: the override drops once the turn is
    // idle, so a picker switch between turns is live immediately — the
    // settle's still-routed guard leaves the switched slot). The settle
    // here is idempotent: an un-armed episode's swap restores the slot
    // it already holds, and the next admission's own settle re-reads
    // fresh state either way.
    if let Some(router) = config.image_model_router.clone() {
        // A weak agent reference: the listener lives ON the agent, so a
        // strong edge would cycle and pin a dropped session's agent.
        let agent_at_end = std::sync::Arc::downgrade(&agent);
        agent
            .subscribe(move |event, _signal| {
                let router = router.clone();
                let agent_at_end = agent_at_end.clone();
                Box::pin(async move {
                    if matches!(event, uh_agent::types::AgentEvent::AgentEnd { .. }) {
                        (router.swap_target)(None);
                        // The agent's per-run override clears with the
                        // route (TS `_clearModelOverrideWhenIdle` drops
                        // it once the turn is idle): a leftover override
                        // would leak into a later `continue_run`'s loop
                        // config — the retry would snapshot the image
                        // model while the stream serves the session one.
                        if let Some(agent) = agent_at_end.upgrade() {
                            agent.set_model_override(None);
                        }
                    }
                    Ok(())
                })
            })
            .await;
    }
    // A message that is not the model's (a prompt, a steered message, a
    // woken turn's notice) starts the polling streak over (`busy_wait`).
    {
        let provisioner = std::sync::Arc::downgrade(&provisioner);
        agent
            .subscribe(move |event, _signal| {
                if crate::tools::busy_wait::should_reset_spin_detector(&event) {
                    if let Some(provisioner) = provisioner.upgrade() {
                        provisioner.reset_polling();
                    }
                }
                Box::pin(async { Ok(()) })
            })
            .await;
    }
    // The boot-notice mailbox becomes the session's next-turn queue:
    // rows parked by a boot that settled mid-build merge in, and later
    // boots (a lazy first-call start) push straight into the live
    // session's queue.
    session.adopt_next_turn_rows(boot_notice_rows);

    // Bind the model facts `model.info` reports.
    turn_boundary.bind(super::turn_boundary::TurnBoundaryRuntime { model_info });

    let goal_driver = wiring.runtime.goal_driver().clone();
    Ok(SessionEngine {
        session,
        skills: resources.skills,
        skill_commands,
        skill_diagnostics: resources.skill_diagnostics,
        prompt_templates: resources.prompts,
        agents_files: resources.agents_files,
        system_prompt,
        goal_driver,
        queued_goal_context_purge: config.queued_goal_context_purge.clone(),
        mcp_manager,
        turn_boundary,
        provisioner,
        wakes,
    })
}

/// The kernel's last background `bash()` settling (or the kernel tearing
/// down while one runs) wakes a host waiting on the session's wakes, then
/// runs the embedding's own callback.
fn background_work_settled(
    wakes: &Arc<super::wakes::SessionWakes>,
    host: Option<crate::kernel::shared::BackgroundWorkSettledCallback>,
) -> crate::kernel::shared::BackgroundWorkSettledCallback {
    let wakes = Arc::clone(wakes);
    Arc::new(move || {
        wakes.poke();
        if let Some(host) = &host {
            host();
        }
    })
}

impl SessionEngine {
    /// Live model-facts bookkeeping for the turn-boundary surface: after
    /// a model switch the registered `model.info` handler follows the
    /// model the session now runs (the TS runtime reads it live, not at
    /// assembly time).
    pub fn update_model_facts(&self, model: &uh_types::ai::Model) {
        self.turn_boundary
            .set_hears(uh_types::ai::takes_audio_input(
                &model.provider,
                &model.api,
                &model.id,
            ));
        super::turn_boundary::TurnBoundaryRequests::rebind_model_facts(
            &self.turn_boundary,
            super::turn_boundary::ModelInfo {
                id: model.id.clone(),
                provider: model.provider.clone(),
                input: model.input.clone(),
            },
        );
    }

    /// The session's kernel provisioner as a weak reference (TS
    /// `AgentSession._ipythonKernelProvisioner`): embeddings mirror it for
    /// lock-free kernel liveness probes (TS `hasBackgroundWork`) without
    /// joining the strong ownership graph — the same weak discipline the
    /// `ipython` tool and the compaction kernel-state probe follow.
    pub fn kernel_provisioner_weak(
        &self,
    ) -> std::sync::Weak<crate::kernel::provisioner::IpythonKernelProvisioner> {
        std::sync::Arc::downgrade(&self.provisioner)
    }

    /// Expand a `/skill:<name>` submission into its `<skill>` block for
    /// the accepted-turn row (TS `_expandSkillCommand`; the row the daemon
    /// emits before admission must match the text the model turn
    /// receives). Non-skill inputs pass through unchanged; the admitted
    /// turn's own expansion is idempotent over the block.
    pub fn expand_skill_submission(&self, text: &str) -> String {
        if !self.skill_commands {
            return text.to_string();
        }
        crate::skills::expand_skill_command(text, &self.skills).0
    }

    /// Withdraw the queued goal-context turns (TS `_clearQueuedGoalContexts`
    /// at the `_pauseGoal`/`_clearGoal`/`_startGoal` command sites): a
    /// minted continuation waiting in the embedding's queue never runs
    /// behind a paused/cleared/replaced goal. The daemon worker owns the
    /// queue lanes; embeddings without one (in-session engines) have no
    /// queued goal contexts and installed no seam.
    pub fn purge_queued_goal_contexts(&self) {
        if let Some(purge) = &self.queued_goal_context_purge {
            purge();
        }
    }

    /// Prompt the session (delegates to `AgentSession::prompt`).
    ///
    /// # Errors
    ///
    /// Returns the underlying turn admission error: an invalid prompt, an
    /// already-busy session under its admission rule, or the turn's own
    /// failure.
    pub async fn prompt(
        &self,
        text: &str,
        options: PromptOptions,
    ) -> anyhow::Result<PromptOutcome> {
        self.session.prompt(text, options).await
    }

    /// Go back to `entry_id`, an entry on the current branch, while no
    /// turn runs: the conversation goes on from there, what came after
    /// stays in the file on a branch of its own, and the goal state follows
    /// the branch. The kernel keeps what it holds.
    ///
    /// # Errors
    ///
    /// Returns an error when the full history cannot be read, or when
    /// `entry_id` is not on the current branch.
    pub async fn rewind_to(&self, entry_id: &str) -> anyhow::Result<()> {
        // The driver-first lock order the goal arms use.
        let mut driver = self.goal_driver.lock().await;
        self.session.rewind_to(entry_id).await?;
        let persistence = self.session.shared_persistence();
        let session = persistence.lock().await;
        driver.reload_from_branch(&session);
        Ok(())
    }

    /// Tear the session's kernel down now (a final namespace snapshot,
    /// like the TS session dispose). Dropping the engine tears the kernel
    /// down too — this is the explicit seam for a host that ends a
    /// session but keeps the engine object alive (the daemon worker's
    /// session disposal), so the kernel process never outlives the
    /// session that owns it.
    pub async fn dispose_kernel(&self) {
        self.provisioner.dispose(None).await;
    }

    /// Release the session's kernel now with a final namespace snapshot,
    /// revivable: the provisioner stays undisposed, and the next kernel
    /// use boots a fresh kernel gated on this stop's flush and revives
    /// the flushed snapshot (TS #2483's `stopKernel({ snapshot: true })`
    /// — the settled-child release arm; the session stays live,
    /// listable, and collectable).
    pub async fn stop_kernel_snapshot(&self) {
        self.provisioner
            .stop_kernel(Some(crate::kernel::shared::KernelShutdownOptions {
                snapshot: true,
                drain_host_requests: true,
            }))
            .await;
    }

    /// Out-of-band kernel bash activity, scoped to this session's live kernel.
    ///
    /// # Errors
    ///
    /// Returns an error when the session has no running kernel, or the
    /// kernel's bash-activity validation or request fails.
    pub async fn bash_activity(
        &self,
        action: &str,
        activity_id: Option<&str>,
        lines: usize,
    ) -> anyhow::Result<serde_json::Value> {
        let manager = self
            .provisioner
            .manager()
            .ok_or_else(|| anyhow::anyhow!("Kernel is not running"))?;
        manager.bash_activity(action, activity_id, lines).await
    }

    /// Hear what changes in the session's kernel (its `bash()` handles,
    /// its cells), across kernel restarts.
    pub fn watch_kernel(&self, listener: crate::kernel::shared::KernelChangeListener) {
        self.provisioner.set_change_listener(Some(listener));
    }

    /// The kernel's last revive of the session's saved namespace, once.
    pub fn take_kernel_restore(&self) -> Option<crate::kernel::state_snapshot::RestoreResult> {
        self.provisioner.take_unreported_restore()
    }

    /// The variables the session's cells made (name, type, size or short
    /// value), read off the cell queue.
    ///
    /// # Errors
    ///
    /// Returns an error when the session has no running kernel, or the
    /// request fails.
    pub async fn kernel_variables(&self) -> anyhow::Result<serde_json::Value> {
        let manager = self
            .provisioner
            .manager()
            .ok_or_else(|| anyhow::anyhow!("Kernel is not running"))?;
        manager.variables().await
    }

    /// A bounded preview of one of the session's variables.
    ///
    /// # Errors
    ///
    /// Returns an error when the session has no running kernel, a cell is
    /// running, the name is not a variable, or the preview fails.
    pub async fn kernel_variable_preview(&self, name: &str) -> anyhow::Result<serde_json::Value> {
        let manager = self
            .provisioner
            .manager()
            .ok_or_else(|| anyhow::anyhow!("Kernel is not running"))?;
        manager.variable_preview(name).await
    }
}

// The unit battery lives in the child module (engine::tests); its use-super
// glob resolves through this facade's bindings and re-exports.
#[cfg(test)]
mod tests;
