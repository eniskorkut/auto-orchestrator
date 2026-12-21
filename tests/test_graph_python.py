#!/usr/bin/env python3
"""Tests for tools/graph_python.py (the stdlib-ast Python extractor)."""
import os
import sys
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import graph_python as g  # noqa: E402

P = "pkg/m.py"


def extract(src: str, path: str = P):
    return g.PythonExtractor().extract(path, src)


def nodes_by_id(res):
    return {n.id: n for n in res.nodes}


def edges_of(res, kind):
    return {(e.src, e.dst, e.confidence) for e in res.edges if e.kind == kind}


class PythonExtractorTests(unittest.TestCase):

    def test_protocol_and_registration(self):
        ex = g.PythonExtractor()
        self.assertEqual(ex.name, "python-ast")
        self.assertEqual(ex.extensions, (".py",))
        self.assertEqual(ex.available(), (True, ""))
        self.assertTrue(callable(ex.available) and callable(ex.extract))
        seen = []
        g.register_all(seen.append)
        self.assertEqual(len(seen), 1)
        self.assertIsInstance(seen[0], g.PythonExtractor)

    def test_file_node_and_empty_file(self):
        res = extract("")
        self.assertIsNone(res.error)
        self.assertEqual(len(res.nodes), 1)
        f = res.nodes[0]
        self.assertEqual((f.id, f.kind, f.name, f.path, f.line), (P, "file", "m.py", P, 1))
        self.assertEqual(res.edges, [])

    def test_classes_functions_and_methods(self):
        src = (
            "class A:\n"
            "    def m(self):\n"
            "        pass\n"
            "\n"
            "def f():\n"
            "    pass\n"
        )
        res = extract(src)
        nodes = nodes_by_id(res)
        self.assertEqual(nodes[f"{P}::A"].kind, "class")
        self.assertEqual(nodes[f"{P}::A.m"].kind, "method")
        self.assertEqual(nodes[f"{P}::A.m"].name, "m")
        self.assertEqual(nodes[f"{P}::f"].kind, "function")
        defines = edges_of(res, "defines")
        self.assertIn((P, f"{P}::A", "exact"), defines)
        self.assertIn((f"{P}::A", f"{P}::A.m", "exact"), defines)
        self.assertIn((P, f"{P}::f", "exact"), defines)

    def test_nested_function_is_function_with_dotted_qualname(self):
        src = (
            "def outer():\n"
            "    def inner():\n"
            "        pass\n"
            "    return inner\n"
        )
        res = extract(src)
        nodes = nodes_by_id(res)
        self.assertEqual(nodes[f"{P}::outer.inner"].kind, "function")
        self.assertEqual(nodes[f"{P}::outer.inner"].name, "inner")

    def test_nested_class_qualname(self):
        src = "class Outer:\n    class Inner:\n        def run(self):\n            pass\n"
        res = extract(src)
        nodes = nodes_by_id(res)
        self.assertEqual(nodes[f"{P}::Outer.Inner"].kind, "class")
        self.assertEqual(nodes[f"{P}::Outer.Inner.run"].kind, "method")

    def test_async_def_and_decorators(self):
        src = (
            "import functools\n"
            "@functools.lru_cache(maxsize=None)\n"
            "async def fetch():\n"
            "    pass\n"
            "class K:\n"
            "    @staticmethod\n"
            "    def s():\n"
            "        pass\n"
        )
        res = extract(src)
        nodes = nodes_by_id(res)
        self.assertEqual(nodes[f"{P}::fetch"].kind, "function")
        self.assertEqual(nodes[f"{P}::K.s"].kind, "method")
        # a decorator call is attributed to the enclosing scope (the file)
        self.assertIn((P, "sym:lru_cache", "inferred"), edges_of(res, "calls"))

    def test_import_forms(self):
        src = (
            "import os.path\n"
            "import json, re as regex\n"
            "from a.b import c\n"
            "from . import sibling\n"
            "from .m import y\n"
            "from .. import up\n"
            "from . import *\n"
        )
        res = extract(src)
        imports = {dst for (_, dst, _) in edges_of(res, "imports")}
        self.assertEqual(
            imports,
            {"mod:os.path", "mod:json", "mod:re", "mod:a.b", "mod:sibling", "mod:m", "mod:up"},
        )
        for (src_id, _, conf) in edges_of(res, "imports"):
            self.assertEqual(src_id, P)
            self.assertEqual(conf, "exact")

    def test_call_forms(self):
        src = (
            "def run():\n"
            "    foo()\n"
            "    obj.bar()\n"
            "    self.baz()\n"
            "    make()(1)\n"
            "    x[0]()\n"
            "    outer(inner(1))\n"
        )
        res = extract(src)
        calls = edges_of(res, "calls")
        src_id = f"{P}::run"
        for name in ("foo", "bar", "baz", "make", "outer", "inner"):
            self.assertIn((src_id, f"sym:{name}", "inferred"), calls)
        # neither Name nor Attribute: skipped (x[0]() has no callee name)
        self.assertFalse(any(dst in ("sym:x", "sym:0") for (_, dst, _) in calls))

    def test_module_level_calls_attributed_to_file(self):
        src = "setup()\ndef f():\n    pass\nVALUE = load()\n"
        res = extract(src)
        calls = edges_of(res, "calls")
        self.assertIn((P, "sym:setup", "inferred"), calls)
        self.assertIn((P, "sym:load", "inferred"), calls)

    def test_method_calls_attributed_to_method(self):
        src = "class A:\n    def m(self):\n        helper()\n"
        res = extract(src)
        self.assertIn((f"{P}::A.m", "sym:helper", "inferred"), edges_of(res, "calls"))

    def test_duplicate_edges_are_removed(self):
        src = "def f():\n    g()\n    g()\n    g()\nimport os\nimport os\n"
        res = extract(src)
        calls = [e for e in res.edges if e.kind == "calls"]
        imports = [e for e in res.edges if e.kind == "imports"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(imports), 1)
        self.assertEqual(len({(e.src, e.dst, e.kind, e.confidence) for e in res.edges}), len(res.edges))

    def test_syntax_error_returns_error_and_file_node(self):
        res = extract("def broken(:\n    pass\n")
        self.assertIsNotNone(res.error)
        self.assertEqual(len(res.nodes), 1)
        self.assertEqual(res.nodes[0].kind, "file")
        self.assertEqual(res.edges, [])

    def test_null_byte_returns_error_without_raising(self):
        res = extract("x = 1\x00\n")
        self.assertIsNotNone(res.error)
        self.assertEqual([n.kind for n in res.nodes], ["file"])

    def test_unicode_identifiers_and_strings(self):
        src = (
            "# -*- coding: utf-8 -*-\n"
            "def işlem_yap(değer):\n"
            "    return çağır('Şükran ğüşiöç')\n"
            "class Ölçü:\n"
            "    def hesapla(self):\n"
            "        return işlem_yap(1)\n"
        )
        res = extract(src)
        nodes = nodes_by_id(res)
        self.assertEqual(nodes[f"{P}::işlem_yap"].kind, "function")
        self.assertEqual(nodes[f"{P}::Ölçü"].kind, "class")
        self.assertEqual(nodes[f"{P}::Ölçü.hesapla"].kind, "method")
        self.assertIn((f"{P}::Ölçü.hesapla", "sym:işlem_yap", "inferred"), edges_of(res, "calls"))
        self.assertIn((f"{P}::işlem_yap", "sym:çağır", "inferred"), edges_of(res, "calls"))

    def test_line_numbers(self):
        src = "\n\nclass A:\n    pass\n\n\nasync def b():\n    pass\n"
        res = extract(src)
        nodes = nodes_by_id(res)
        self.assertEqual(nodes[f"{P}::A"].line, 3)
        self.assertEqual(nodes[f"{P}::b"].line, 7)
        self.assertEqual(nodes[P].line, 1)

    def test_duplicate_definition_keeps_first_node(self):
        src = "if True:\n    def f():\n        pass\nelse:\n    def f():\n        pass\n"
        res = extract(src)
        f_nodes = [n for n in res.nodes if n.id == f"{P}::f"]
        self.assertEqual(len(f_nodes), 1)
        self.assertEqual(f_nodes[0].line, 2)

    def test_self_extract_vault_module(self):
        with open(os.path.join(ROOT, "tools", "vault.py"), encoding="utf-8") as fh:
            text = fh.read()
        res = g.PythonExtractor().extract("tools/vault.py", text)
        self.assertIsNone(res.error)
        self.assertGreater(len(res.nodes), 10)
        self.assertGreater(len(res.edges), 10)


if __name__ == "__main__":
    unittest.main()
