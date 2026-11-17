@echo off
rem ===========================================================================
rem 用本机大模型跑 pc_agent（不联网、不需要 API key）
rem
rem   run_local.bat "画一个转动的电风扇"      普通跑法
rem   run_local.bat "一个在跑步的人" --anim    其它参数原样透传
rem
rem 前提：本机 ninfer 引擎在 http://127.0.0.1:8091 上跑着（/health 返回 ok）。
rem 想换回云端 DeepSeek：不要用这个 bat，直接 set DEEPSEEK_API_KEY 后跑 agent.py。
rem ===========================================================================
set OLED_AGENT_API_KEY=local
set OLED_AGENT_BASE_URL=http://127.0.0.1:8091/v1
set OLED_AGENT_MODEL=ninfer-local
rem 本机模型每秒只有 ~18 token，云端默认的 30/60 秒超时会把"慢"误判成"挂了"
set OLED_AGENT_LLM_TIMEOUT=180

python "%~dp0agent.py" %*
