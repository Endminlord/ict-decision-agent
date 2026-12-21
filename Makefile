# make test 默认离线；make full 在已配置开发环境运行完整验收（含本地服务）。
.PHONY: test eval retrieval ritual adv full all

test:
	@python3 -B -m unittest discover -s tools/tests -p "test_*.py"
	@python3 -m unittest discover -s mcp/tests -p "test_retrieval*.py"
	@cd track2-mcp && for t in tests/test_*.py; do echo "== $$t"; python3 $$t || exit 1; done

eval:
	python3 tools/eval-stratified.py

retrieval:
	python3 tools/eval-retrieval.py

ritual:
	python3 tools/verify-ritual.py full

adv:
	python3 tools/verify-ritual.py adv

all: test eval ritual

# 完整演示与索引验收依赖本地 ES、向量服务和已配置的语料。
full:
	bash tools/verify-all.sh
