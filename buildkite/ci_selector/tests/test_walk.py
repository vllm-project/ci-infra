# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the vLLM project
"""The graph's AST walkers must see what the stdlib's see, in the same order:
edges, literal sets and the `nodes[0]` module read all depend on it."""

import ast
from pathlib import Path

import ci_selector
from ci_selector.codemap.graph import walk


def _visits(base, tree):
    """Every call made by a visitor and by a subclass that overrides one of its
    handlers, which must not get the parent's cached one."""

    class Visitor(base):
        def visit(self, node):
            log.append(node)
            super().visit(node)

        def visit_FunctionDef(self, node):
            log.append("def")
            self.generic_visit(node)

        def visit_Name(self, node):
            log.append("name")

    class Subclass(Visitor):
        def visit_Name(self, node):
            log.append("subclass name")

    log = []
    Visitor().visit(tree)
    Subclass().visit(tree)
    return log


def test_the_walkers_match_the_stdlib():
    for path in Path(ci_selector.__file__).parent.rglob("*.py"):
        tree = ast.parse(path.read_text())
        nodes = list(ast.walk(tree))
        assert list(walk.walk(tree)) == nodes
        for node in nodes:
            assert [*walk.iter_child_nodes(node)] == [*ast.iter_child_nodes(node)]
        assert _visits(walk.NodeVisitor, tree) == _visits(ast.NodeVisitor, tree)
