The live `split_part(text, text, integer)` case was retired because the R9e
portable guard no longer splits origin strings when sealing. The function
still exists in PostgreSQL; it is no longer reachable in the reviewed clock
graph. The live F5 mutation cases now derive from the reviewed graph that the
database tests independently check. The old dependency remains covered by the
historical rollback-graph controls. The retired identity is disclosed
explicitly in the clock and native census reconciliation, not silently dropped.
