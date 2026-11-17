@echo off
rem ===========================================================================
rem 用本机大模型起 HTTP 服务（浏览器界面 + /dispatch + /play + 知识问答）
rem
rem   run_local_api.bat                         起服务并自动开浏览器
rem   run_local_api.bat --listen-port 8766
rem
rem 界面上的"画一只猫"、"什么是拉普拉斯变换"都会走本机 8091 引擎：
rem   - 画面：规则层命中就直接画；命中不了才问模型写 draw() 代码
rem   - 知识：先查本地 knowledge_db.json；没命中才问模型
rem ===========================================================================
set OLED_AGENT_API_KEY=local
set OLED_AGENT_BASE_URL=http://127.0.0.1:8091/v1
set OLED_AGENT_MODEL=ninfer-local
set OLED_AGENT_LLM_TIMEOUT=180

python "%~dp0api.py" --open %*
