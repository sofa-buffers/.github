import tempfile
import unittest
from pathlib import Path
from unittest import mock

import audit_minimum_versions


class Minimum(unittest.TestCase):
    def test_lowest_allowed_version(self):
        for spec, ecosystem, want in [
            ("0.8", "crates.io", "0.8.0"),
            ("0.9.4", "crates.io", "0.9.4"),
            (">=1, <1.0.158", "crates.io", "1.0.0"),
            (">=61", "PyPI", "61"),
            (">=3.0,!=3.3.0", "PyPI", "3.0"),
            ("^0.12.0", "npm", "0.12.0"),
            ("^16.8 || ^17", "npm", "16.8.0"),
            (">= 2.0 < 3", "npm", "2.0.0"),
            ("2.4.21", "Maven", "2.4.21"),
        ]:
            self.assertEqual(audit_minimum_versions.minimum(spec, ecosystem), want, spec)

    def test_no_minimum(self):
        for spec in ("", "*", "<2"):
            self.assertIsNone(audit_minimum_versions.minimum(spec, "PyPI"), spec)


class Scan(unittest.TestCase):
    def run_scan(self, files, vulns):
        with tempfile.TemporaryDirectory() as tmp:
            for name, text in files.items():
                path = Path(tmp) / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
            with mock.patch.object(audit_minimum_versions, "osv", side_effect=lambda *a: vulns.get(a[1], [])), \
                    mock.patch("builtins.print"):
                return audit_minimum_versions.main(Path(tmp))

    CARGO = '[dependencies]\nheapless = "0.8"\n[dev-dependencies]\nlibc = "0.2"\n'
    BAD = {"heapless": [{"id": "RUSTSEC-1", "aliases": ["CVE-1"]}]}

    def test_an_advisory_on_a_minimum_fails(self):
        self.assertEqual(self.run_scan({"Cargo.toml": self.CARGO}, self.BAD), 1)

    def test_an_accepted_advisory_passes(self):
        ignore = "heapless@0.8.0 CVE-1  # why\n"
        files = {"Cargo.toml": self.CARGO, ".github/audit-ignore": ignore}
        self.assertEqual(self.run_scan(files, self.BAD), 0)

    def test_test_tooling_is_not_checked(self):
        self.assertEqual(self.run_scan({"Cargo.toml": self.CARGO}, {"libc": [{"id": "X"}]}), 0)

    def test_what_cannot_be_checked_fails(self):
        zon = '.{ .dependencies = .{ .foo = .{ .url = "x" } } }'
        self.assertEqual(self.run_scan({"build.zig.zon": zon}, {}), 1)


if __name__ == "__main__":
    unittest.main()
