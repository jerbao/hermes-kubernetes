# Pendências

- [ ] 2026-12-13 tests/vigiles/smoke_terminal.py:98: o smoke roda contra o docker do PC sem isolar; uma rodada de mutação do reap já derrubou krosm-pg e krosm-minio. limite: só é seguro num PC sem containers de outros. gatilho: antes de qualquer nova execução do smoke ou de mutantes do reap. origem: 9a1d7f7 (merge e323545, head 0fa9ddc). card: t_b80a6366
