"""JUnit XML for CI: one test case per check, so failed checks show up in your CI's test view."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from ..report import Report


def junit_xml(report: Report, suite: str | None = None) -> str:
    """The report's checks as a JUnit XML document (``fail`` -> failure, ``error`` -> error)."""
    counts = report.counts()
    name = suite or report.env
    root = ET.Element("testsuites", name="agentfixture", tests=str(len(report.checks)),
                      failures=str(counts.get("fail", 0)), errors=str(counts.get("error", 0)))
    ts = ET.SubElement(root, "testsuite", name=name, tests=str(len(report.checks)),
                       failures=str(counts.get("fail", 0)), errors=str(counts.get("error", 0)), skipped="0",
                       time="0", timestamp=report.started_at.isoformat())
    props = ET.SubElement(ts, "properties")
    ET.SubElement(props, "property", name="seed", value=str(report.seed))
    ET.SubElement(props, "property", name="simulated_seconds", value=f"{report.elapsed:.1f}")
    for c in report.checks:
        tc = ET.SubElement(ts, "testcase", classname=f"agentfixture.{name}", name=c.name, time="0")
        ET.SubElement(ET.SubElement(tc, "properties"), "property", name="severity", value=c.severity)
        if c.status == "fail":
            ET.SubElement(tc, "failure", type=f"severity:{c.severity}",
                          message=f"check failed ({c.severity}): {c.name}").text = c.detail or None
        elif c.status == "error":
            ET.SubElement(tc, "error", type=f"severity:{c.severity}",
                          message=f"check could not be evaluated: {c.detail}").text = c.detail
    blocked = report.blocked
    if blocked:
        out = "\n".join(f"blocked outbound connection to {f['host']}" + (f":{f['port']}" if f.get("port") is not None else
                                                                       " (DNS lookup)") for f in blocked)
        ET.SubElement(ts, "system-out").text = out
    ET.indent(root)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def write_junit(report: Report, path: str | Path, suite: str | None = None) -> Path:
    p = Path(path)
    p.write_text(junit_xml(report, suite), encoding="utf-8")
    return p
