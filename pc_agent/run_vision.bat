@echo off
rem ===========================================================================
rem  run_vision.bat -- local 27B writes the code, a VISION model reviews the render
rem
rem  run_vision.bat "a hot air balloon"          normal run
rem  run_vision.bat "a standing elephant" --anim other args are passed through
rem
rem  WHY TWO MODELS:
rem    ninfer-local (the code writer) is a TEXT-ONLY model -- /v1/models reports
rem    modalities.vision=false, so it cannot see what it drew and can only write
rem    blind coordinates. The reviewer must be a multimodal model, configured with
rem    the four OLED_CRITIC_* variables below.
rem
rem  REQUIREMENTS:
rem    1) the ninfer engine is up on http://127.0.0.1:8091  (start-8g.bat)
rem    2) OLED_CRITIC_BASE_URL and OLED_CRITIC_MODEL are set to an endpoint that
rem       accepts image input (KEY optional for local endpoints)
rem
rem  NOTE: this file is deliberately ASCII-only. cmd.exe parses .bat as GBK and
rem  UTF-8 Chinese comments break the parser into "not recognized as a command".
rem ===========================================================================

set OLED_AGENT_API_KEY=local
set OLED_AGENT_BASE_URL=http://127.0.0.1:8091/v1
set OLED_AGENT_MODEL=ninfer-local
rem the local model does ~18 tok/s; the cloud default 30/60s timeout misreads it as dead
set OLED_AGENT_LLM_TIMEOUT=300

rem ---- visual critique (leave unset to skip: behaviour equals run_local.bat) ----
rem COST WARNING: a vision model bills PER IMAGE. One review call sends a
rem 1152x192 PNG (~400-500 image tokens) + ~200 text tokens. Two rounds = 2 image
rem calls per drawing. Do NOT point this at a flagship model unless you have
rem checked the per-image price - one flagship image call can cost as much as
rem dozens of text calls. Prefer a local model or a cheap vision tier.
rem
rem RECOMMENDED: local vision model through Ollama (free, no key, no network)
rem   ollama pull qwen2.5vl:3b
rem   set OLED_CRITIC_BASE_URL=http://127.0.0.1:11434/v1
rem   set OLED_CRITIC_MODEL=qwen2.5vl:3b
rem
rem cheap cloud alternatives if you have an account (check current pricing):
rem   set OLED_CRITIC_BASE_URL=https://open.bigmodel.cn/api/paas/v4
rem   set OLED_CRITIC_MODEL=glm-4v-flash
if "%OLED_CRITIC_BASE_URL%"=="" (
  echo [vision] OLED_CRITIC_BASE_URL not set - visual critique OFF, same as run_local.bat
  echo [vision] set OLED_CRITIC_BASE_URL / OLED_CRITIC_API_KEY / OLED_CRITIC_MODEL to enable
)
rem rounds: 0 = off, default 2. Each round = one look + one rewrite.
if "%OLED_CRITIC_ROUNDS%"=="" set OLED_CRITIC_ROUNDS=2
rem hard cap on image calls (a safety net independent of ROUNDS)
if "%OLED_CRITIC_MAX_IMAGES%"=="" set OLED_CRITIC_MAX_IMAGES=2

python "%~dp0agent.py" %*
