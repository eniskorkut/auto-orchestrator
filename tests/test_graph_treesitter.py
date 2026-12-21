from __future__ import annotations

import unittest

from tools import graph_treesitter as g
from tools.graph_types import ExtractResult


class FakeNode:
    """Minimal stand-in for a tree-sitter node."""

    def __init__(self, type, children=(), fields=None, text="", start=(0, 0)):
        self.type = type
        self.children = list(children)
        self._fields = fields or {}
        self.text = text
        self.start_point = start

    def child_by_field_name(self, name):
        return self._fields.get(name)


def ident(text, line=0):
    return FakeNode("identifier", text=text, start=(line, 0))


def prop(text):
    return FakeNode("property_identifier", text=text)


def member_call(obj, method):
    """Builds `obj.method()` as a call_expression with a member_expression callee."""
    member = FakeNode("member_expression", children=[ident(obj)],
                      fields={"object": ident(obj), "property": prop(method)})
    args = FakeNode("arguments")
    return FakeNode("call_expression", children=[member, args],
                    fields={"function": member, "arguments": args})


def expr_stmt(call):
    return FakeNode("expression_statement", children=[call])


def edges_of(result, kind):
    return {(e.src, e.dst, e.confidence) for e in result.edges if e.kind == kind}


def ids_of(result):
    return {n.id for n in result.nodes}


AVAILABLE = g.TreeSitterJsExtractor().available()[0]
REAL = unittest.skipUnless(AVAILABLE, "tree-sitter not installed")


class AvailabilityTests(unittest.TestCase):
    def test_available_returns_bool_and_str_pair(self):
        ok, reason = g.TreeSitterJsExtractor().available()
        self.assertIsInstance(ok, bool)
        self.assertIsInstance(reason, str)
        if not ok:
            self.assertEqual(reason, g.INSTALL_HINT)

    def test_extract_never_raises_and_always_has_file_node(self):
        ext = g.TreeSitterJsExtractor()
        result = ext.extract("pkg/a.js", "function f(){}")
        self.assertIsInstance(result, ExtractResult)
        self.assertIn("pkg/a.js", ids_of(result))
        if not AVAILABLE:
            self.assertEqual(result.error, g.INSTALL_HINT)
            self.assertEqual([n.id for n in result.nodes], ["pkg/a.js"])

    def test_extractor_metadata(self):
        ext = g.TreeSitterJsExtractor()
        self.assertEqual(ext.name, "tree-sitter-js")
        self.assertEqual(ext.extensions, (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx"))

    def test_grammar_dispatch_by_extension(self):
        self.assertEqual(g._grammar_for(".ts"), "typescript")
        self.assertEqual(g._grammar_for(".tsx"), "tsx")
        self.assertEqual(g._grammar_for(".js"), "javascript")
        self.assertEqual(g._grammar_for(".JSX"), "javascript")

    def test_register_all_registers_one_extractor(self):
        registered = []
        g.register_all(registered.append)
        self.assertEqual(len(registered), 1)
        self.assertIsInstance(registered[0], g.TreeSitterJsExtractor)


class SpecifierTests(unittest.TestCase):
    def test_relative_path_with_extension(self):
        self.assertEqual(g.normalize_specifier("./utils/fmt.js"), "utils/fmt")

    def test_parent_segments_removed(self):
        self.assertEqual(g.normalize_specifier("../x"), "x")
        self.assertEqual(g.normalize_specifier("../../a/b.ts"), "a/b")

    def test_scoped_package_kept(self):
        self.assertEqual(g.normalize_specifier("@scope/pkg"), "@scope/pkg")

    def test_package_subpath_kept(self):
        self.assertEqual(g.normalize_specifier("pkg/sub"), "pkg/sub")

    def test_dots_inside_package_name_kept(self):
        self.assertEqual(g.normalize_specifier("lodash.debounce"), "lodash.debounce")


class FakeNodeWalkTests(unittest.TestCase):
    def test_class_with_method_and_member_call(self):
        method_body = FakeNode("statement_block", children=[expr_stmt(member_call("this", "go"))])
        method = FakeNode("method_definition", children=[prop("run"), method_body],
                          fields={"name": prop("run"), "body": method_body}, start=(2, 2))
        class_body = FakeNode("class_body", children=[method])
        cls = FakeNode("class_declaration", children=[ident("Svc"), class_body],
                       fields={"name": ident("Svc"), "body": class_body}, start=(1, 0))
        result = g.extract_tree(FakeNode("program", children=[cls]), "a.js")

        self.assertIsNone(result.error)
        by_id = {n.id: n for n in result.nodes}
        self.assertEqual(by_id["a.js::Svc"].kind, "class")
        self.assertEqual(by_id["a.js::Svc.run"].kind, "method")
        self.assertEqual(by_id["a.js::Svc.run"].name, "run")
        self.assertEqual(by_id["a.js::Svc.run"].line, 3)
        self.assertIn(("a.js", "a.js::Svc", "exact"), edges_of(result, "defines"))
        self.assertIn(("a.js::Svc", "a.js::Svc.run", "exact"), edges_of(result, "defines"))
        self.assertEqual(edges_of(result, "calls"), {("a.js::Svc.run", "sym:go", "inferred")})

    def test_arrow_function_assigned_to_const(self):
        call = FakeNode("call_expression", children=[ident("helper")],
                        fields={"function": ident("helper")})
        arrow = FakeNode("arrow_function", children=[FakeNode("formal_parameters"), call])
        declarator = FakeNode("variable_declarator", children=[ident("make"), arrow],
                              fields={"name": ident("make"), "value": arrow})
        lex = FakeNode("lexical_declaration", children=[declarator])
        result = g.extract_tree(FakeNode("program", children=[lex]), "a.js")

        by_id = {n.id: n for n in result.nodes}
        self.assertEqual(by_id["a.js::make"].kind, "function")
        self.assertIn(("a.js", "a.js::make", "exact"), edges_of(result, "defines"))
        self.assertEqual(edges_of(result, "calls"), {("a.js::make", "sym:helper", "inferred")})

    def test_require_and_import_become_imports_edges(self):
        args = FakeNode("arguments", children=[FakeNode("string", text="'../lib/path'")])
        req = FakeNode("call_expression", children=[ident("require"), args],
                       fields={"function": ident("require"), "arguments": args})
        imp = FakeNode("import_statement",
                       children=[FakeNode("string", text="'./utils/fmt.js'")],
                       fields={"source": FakeNode("string", text="'./utils/fmt.js'")})
        result = g.extract_tree(FakeNode("program", children=[expr_stmt(req), imp]), "a.js")

        self.assertEqual(edges_of(result, "imports"),
                         {("a.js", "mod:lib/path", "exact"), ("a.js", "mod:utils/fmt", "exact")})
        self.assertEqual(edges_of(result, "calls"), set())

    def test_repeated_member_call_is_deduplicated(self):
        body = [expr_stmt(member_call("this", "go")), expr_stmt(member_call("this", "go"))]
        result = g.extract_tree(FakeNode("program", children=body), "a.js")
        self.assertEqual(edges_of(result, "calls"), {("a.js", "sym:go", "inferred")})
        self.assertEqual(len([e for e in result.edges if e.kind == "calls"]), 1)

    def test_function_nested_in_function_is_not_a_symbol(self):
        inner = FakeNode("function_declaration", children=[ident("inner")],
                         fields={"name": ident("inner")})
        outer = FakeNode("function_declaration", children=[ident("outer"), inner],
                         fields={"name": ident("outer")})
        result = g.extract_tree(FakeNode("program", children=[outer]), "a.js")
        self.assertIn("a.js::outer", ids_of(result))
        self.assertNotIn("a.js::inner", ids_of(result))


SRC_JS = """import { fmt } from './utils/fmt.js';
const path = require('../lib/path');
class Svc {
  run(x) { return helper(x).go(); }
}
const make = () => new Svc();
function helper(v) { return fmt(v); }
"""

SRC_TS = """import type { Item } from "./types";
export class Repo<T> {
  load(id: string): T | undefined { return this.get(id); }
  get(id: string): T | undefined { return undefined; }
}
export const make = async (a: number): Promise<number> => twice(a);
function twice(n: number): number { return n * 2; }
export { z } from "@scope/pkg/sub.ts";
"""


@REAL
class RealParserTests(unittest.TestCase):
    def test_real_javascript_symbols_imports_and_calls(self):
        result = g.TreeSitterJsExtractor().extract("a.js", SRC_JS)
        self.assertIsNone(result.error)
        ids = ids_of(result)
        for expected in ("a.js::Svc", "a.js::Svc.run", "a.js::make", "a.js::helper"):
            self.assertIn(expected, ids)
        self.assertEqual(edges_of(result, "imports"),
                         {("a.js", "mod:utils/fmt", "exact"), ("a.js", "mod:lib/path", "exact")})
        calls = edges_of(result, "calls")
        self.assertIn(("a.js::Svc.run", "sym:helper", "inferred"), calls)
        self.assertIn(("a.js::Svc.run", "sym:go", "inferred"), calls)
        self.assertIn(("a.js::helper", "sym:fmt", "inferred"), calls)

    def test_real_typescript_symbols_imports_and_calls(self):
        result = g.TreeSitterJsExtractor().extract("b.ts", SRC_TS)
        self.assertIsNone(result.error)
        ids = ids_of(result)
        for expected in ("b.ts::Repo", "b.ts::Repo.load", "b.ts::Repo.get",
                         "b.ts::make", "b.ts::twice"):
            self.assertIn(expected, ids)
        imports = edges_of(result, "imports")
        self.assertIn(("b.ts", "mod:types", "exact"), imports)
        self.assertIn(("b.ts", "mod:@scope/pkg/sub", "exact"), imports)
        calls = edges_of(result, "calls")
        self.assertIn(("b.ts::Repo.load", "sym:get", "inferred"), calls)
        self.assertIn(("b.ts::make", "sym:twice", "inferred"), calls)

    def test_real_syntax_error_does_not_raise(self):
        result = g.TreeSitterJsExtractor().extract("c.js", "function ((( {{{ class")
        self.assertIsInstance(result, ExtractResult)
        self.assertIn("c.js", ids_of(result))


if __name__ == "__main__":
    unittest.main()
