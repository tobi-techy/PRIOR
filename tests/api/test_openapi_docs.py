"""The published reference has to say the same thing the server does.

`docs/openapi.json` is what developers read and what the docs site renders as a playground per
endpoint. It is generated, so these tests fail when a route is added without words for it, and
when the committed file has drifted from `python -m scripts.docs.export_openapi`.
"""

from __future__ import annotations

import json
import unittest

from scripts.docs.export_openapi import EXAMPLES, TARGET, build, key_shaped, render, route_table
from scripts.docs.openapi_meta import OPERATIONS


class OpenApiDocsTest(unittest.TestCase):
    def test_metadata_covers_every_route_and_nothing_more(self) -> None:
        routes = set(route_table())
        documented = set(OPERATIONS)
        self.assertEqual(routes - documented, set(), "routes with no docs metadata")
        self.assertEqual(documented - routes, set(), "docs metadata for routes that do not exist")

    def test_every_operation_carries_what_a_reader_needs(self) -> None:
        spec = build()
        self.assertEqual(sum(len(methods) for methods in spec["paths"].values()), len(route_table()))

        scopes = {(method, path): route["scope"] for (method, path), route in route_table().items()}
        for path, methods in spec["paths"].items():
            for method, operation in methods.items():
                where = f"{method.upper()} {path}"
                with self.subTest(where):
                    self.assertTrue(operation["summary"], where)
                    self.assertGreater(len(operation["description"]), 60, where)
                    self.assertTrue(operation["tags"], where)
                    self.assertTrue(
                        any(code.startswith("2") for code in operation["responses"]), where
                    )
                    scope = operation["x-prior-scope"]
                    self.assertEqual(scope, scopes[(method.upper(), path)], where)
                    if scope == "public":
                        self.assertNotIn("security", operation, where)
                    else:
                        self.assertEqual(operation["security"], [{"bearerAuth": []}], where)
                        self.assertIn("401", operation["responses"], where)
                        self.assertIn("403", operation["responses"], where)

    def test_the_committed_spec_is_the_one_the_code_builds(self) -> None:
        self.assertTrue(TARGET.exists(), f"{TARGET} is missing: run python -m scripts.docs.export_openapi")
        self.assertEqual(TARGET.read_text(), render(build()))

    def test_no_key_shaped_string_is_published(self) -> None:
        self.assertEqual(key_shaped(json.loads(TARGET.read_text())), [])
        self.assertEqual(key_shaped(json.loads(EXAMPLES.read_text())), [])


if __name__ == "__main__":
    unittest.main()
