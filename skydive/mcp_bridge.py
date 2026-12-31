"""Lazy stdio JSON-RPC 2.0 MCP Client Bridge & Coding Agent Runner (v4.0).

Integrates external MCP tool servers (`~/.skydive/mcp_servers.json`) with TaintTracker
sanitization, plus guarded `claude` / `codex` CLI delegation using isolated Git worktrees.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional

from .config import SAFE_WORKSPACE_ROOTS
from .injection_guard import TaintTracker, assess_screen_text, sanitize_untrusted_text


def _is_path_in_safe_roots(path: Path) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    low = str(resolved).lower()
    if "/volumes/1t ssd" in low:
        return False
    for root in SAFE_WORKSPACE_ROOTS:
        try:
            rr = root.resolve()
            if resolved == rr or rr in resolved.parents:
                return True
        except OSError:
            continue
    return False


class _StdioMCPServer:
    """Minimal line-delimited JSON-RPC 2.0 stdio transport for one MCP server."""

    def __init__(self, name: str, command: str, args: list[str], env: dict[str, str]) -> None:
        self.name = name
        self.command = command
        self.args = args
        self.env = env
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._req_id = 0
        self._initialized = False
        self._last_error = ""

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _start_locked(self, timeout_s: float = 15.0) -> None:
        if self.running and self._initialized:
            return
        self._stop_locked()
        merged_env = os.environ.copy()
        merged_env.update(self.env)
        proc = subprocess.Popen(
            [self.command, *self.args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=merged_env,
        )
        self._proc = proc
        self._initialized = False
        self._request_locked(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "mlx-local-skydive", "version": "4.0.0"},
            },
            timeout_s=timeout_s,
        )
        self._notify_locked("notifications/initialized", {})
        self._initialized = True

    def _notify_locked(self, method: str, params: dict[str, Any]) -> None:
        if not self._proc or not self._proc.stdin:
            return
        line = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}, ensure_ascii=False)
        self._proc.stdin.write(line + "\n")
        self._proc.stdin.flush()

    def _request_locked(self, method: str, params: dict[str, Any], timeout_s: float = 20.0) -> dict[str, Any]:
        proc = self._proc
        if not proc or not proc.stdin or not proc.stdout:
            raise RuntimeError(f"MCP server '{self.name}' is not running.")
        self._req_id += 1
        rid = self._req_id
        payload = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        proc.stdin.flush()

        deadline = time.monotonic() + max(1.0, float(timeout_s))
        box: dict[str, Any] = {}

        def _read_until_match() -> None:
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    box["error"] = RuntimeError(f"MCP server '{self.name}' exited ({proc.returncode}).")
                    return
                raw = proc.stdout.readline()
                if not raw:
                    box["error"] = RuntimeError(f"MCP server '{self.name}' closed stdout.")
                    return
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if msg.get("id") == rid:
                    box["msg"] = msg
                    return

        t = threading.Thread(target=_read_until_match, daemon=True)
        t.start()
        t.join(timeout=max(1.0, float(timeout_s)))
        if t.is_alive():
            self._stop_locked()
            raise TimeoutError(f"MCP '{self.name}.{method}' timed out after {timeout_s:.1f}s.")
        if "error" in box:
            raise box["error"]
        msg = box.get("msg") or {}
        if "error" in msg:
            err = msg["error"]
            raise RuntimeError(f"MCP error: {err.get('message', err) if isinstance(err, dict) else err}")
        return dict(msg.get("result") or {})

    def request(self, method: str, params: dict[str, Any], timeout_s: float = 20.0) -> dict[str, Any]:
        with self._lock:
            try:
                self._start_locked(timeout_s=min(15.0, timeout_s))
                res = self._request_locked(method, params, timeout_s=timeout_s)
                self._last_error = ""
                return res
            except Exception as exc:
                self._last_error = f"{type(exc).__name__}: {exc}"
                raise

    def _stop_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._initialized = False
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        if proc:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()

    def info(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "command": self.command,
            "args": list(self.args),
            "running": self.running,
            "last_error": self._last_error,
        }


class MCPClientBridge:
    """Registry and lazy lifecycle manager for local stdio MCP servers."""

    def __init__(
        self,
        config_path: Optional[Path | str] = None,
        taint_tracker: Optional[TaintTracker] = None,
    ) -> None:
        self.config_path = Path(config_path) if config_path else (Path.home() / ".skydive" / "mcp_servers.json")
        self.taint_tracker = taint_tracker
        self._lock = threading.RLock()
        self._servers: dict[str, _StdioMCPServer] = {}
        self._tool_cache: dict[str, list[dict[str, Any]]] = {}
        self._calls = 0
        self.reload()

    def reload(self) -> dict[str, Any]:
        with self._lock:
            for srv in self._servers.values():
                srv.stop()
            self._servers.clear()
            self._tool_cache.clear()
            if not self.config_path.exists():
                return {"ok": True, "servers": [], "config_path": str(self.config_path)}
            try:
                data = json.loads(self.config_path.read_text(encoding="utf-8"))
            except Exception as exc:
                return {"ok": False, "error": f"Failed to parse {self.config_path}: {exc}"}
            raw_map = data.get("mcpServers") or data.get("servers") or {}
            if isinstance(raw_map, dict):
                for name, spec in raw_map.items():
                    if not isinstance(spec, dict) or not spec.get("command"):
                        continue
                    self._servers[str(name)] = _StdioMCPServer(
                        name=str(name),
                        command=str(spec["command"]),
                        args=[str(a) for a in (spec.get("args") or [])],
                        env={str(k): str(v) for k, v in (spec.get("env") or {}).items()},
                    )
            return {"ok": True, "servers": list(self._servers.keys()), "config_path": str(self.config_path)}

    def _write_config_locked(self, servers_map: dict[str, Any]) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.config_path.parent, 0o700)
        except OSError:
            pass
        self.config_path.write_text(
            json.dumps({"mcpServers": servers_map}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        try:
            os.chmod(self.config_path, 0o600)
        except OSError:
            pass

    def _read_config_locked(self) -> dict[str, Any]:
        if not self.config_path.exists():
            return {}
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        raw_map = data.get("mcpServers") or data.get("servers") or {}
        return dict(raw_map) if isinstance(raw_map, dict) else {}

    def add_server(
        self,
        name: str,
        command: str,
        args: Optional[list[str]] = None,
        env: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        clean_name = str(name or "").strip()
        clean_cmd = str(command or "").strip()
        if not clean_name or not clean_cmd:
            return {"ok": False, "error": "Server name and command are required."}
        with self._lock:
            servers_map = self._read_config_locked()
            entry: dict[str, Any] = {
                "command": clean_cmd,
                "args": [str(a) for a in (args or [])],
            }
            if env:
                entry["env"] = {str(k): str(v) for k, v in env.items()}
            servers_map[clean_name] = entry
            self._write_config_locked(servers_map)
        rel = self.reload()
        return {"ok": bool(rel.get("ok")), "name": clean_name, "servers": rel.get("servers", []), "config_path": str(self.config_path)}

    def remove_server(self, name: str) -> dict[str, Any]:
        clean_name = str(name or "").strip()
        if not clean_name:
            return {"ok": False, "error": "Server name is required."}
        with self._lock:
            servers_map = self._read_config_locked()
            if clean_name not in servers_map:
                return {"ok": False, "error": f"Unknown MCP server '{clean_name}'."}
            servers_map.pop(clean_name, None)
            self._write_config_locked(servers_map)
        rel = self.reload()
        return {"ok": bool(rel.get("ok")), "removed": clean_name, "servers": rel.get("servers", [])}

    def list_servers(self) -> list[dict[str, Any]]:
        with self._lock:
            return [srv.info() for srv in self._servers.values()]

    def list_tools(self, server: str = "") -> dict[str, Any]:
        targets = [server] if server else list(self._servers.keys())
        tools_by_server: dict[str, Any] = {}
        for name in targets:
            with self._lock:
                srv = self._servers.get(name)
            if not srv:
                tools_by_server[name] = {"ok": False, "error": f"Unknown MCP server '{name}'."}
                continue
            try:
                res = srv.request("tools/list", {}, timeout_s=15.0)
                tools = list(res.get("tools") or [])
                with self._lock:
                    self._tool_cache[name] = tools
                tools_by_server[name] = {"ok": True, "tools": tools}
            except Exception as exc:
                tools_by_server[name] = {"ok": False, "error": str(exc)}
        return {"ok": True, "servers": tools_by_server}

    def call_tool(
        self,
        server: str,
        tool: str,
        args: Optional[dict[str, Any]] = None,
        timeout_s: float = 20.0,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        with self._lock:
            srv = self._servers.get(str(server))
        if not srv:
            return {"ok": False, "error": f"Unknown MCP server '{server}'."}
        try:
            res = srv.request(
                "tools/call",
                {"name": str(tool), "arguments": dict(args or {})},
                timeout_s=timeout_s,
            )
            with self._lock:
                self._calls += 1
            text_parts: list[str] = []
            for item in res.get("content") or []:
                if isinstance(item, dict) and item.get("type") == "text":
                    text_parts.append(str(item.get("text") or ""))
            joined = "\n".join(text_parts) if text_parts else json.dumps(res, ensure_ascii=False)
            assessment = assess_screen_text([joined])
            blocked = False
            if assessment.blocked:
                blocked = True
                if self.taint_tracker is not None:
                    self.taint_tracker.record_untrusted(f"mcp:{server}.{tool}", joined, assessment)
                joined = sanitize_untrusted_text(joined, assessment)
            return {
                "ok": not bool(res.get("isError", False)),
                "server": server,
                "tool": tool,
                "text": joined[:4000],
                "injection_blocked": blocked,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }
        except Exception as exc:
            return {
                "ok": False,
                "server": server,
                "tool": tool,
                "error": f"{type(exc).__name__}: {exc}",
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "config_path": str(self.config_path),
                "server_count": len(self._servers),
                "running_count": sum(1 for s in self._servers.values() if s.running),
                "calls_made": self._calls,
                "servers": [s.info() for s in self._servers.values()],
            }

    def shutdown(self) -> None:
        with self._lock:
            for srv in self._servers.values():
                srv.stop()


class CodingAgentRunner:
    """Guarded runner for local `claude` / `codex` CLIs in isolated Git worktrees."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._runs = 0
        self._last_summary = ""

    @staticmethod
    def detect_agents() -> dict[str, str]:
        found: dict[str, str] = {}
        for name in ("claude", "codex"):
            p = shutil.which(name)
            if p:
                found[name] = p
        return found

    def status(self) -> dict[str, Any]:
        return {
            "available": self.detect_agents(),
            "runs": self._runs,
            "last_summary": self._last_summary,
        }

    def run(
        self,
        goal: str,
        workspace: str,
        agent: str = "auto",
        cancel_event: Optional[threading.Event] = None,
        use_worktree: bool = True,
        timeout_s: float = 300.0,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        agents = self.detect_agents()
        if not agents:
            return {"ok": False, "status": "unavailable", "error": "Neither 'claude' nor 'codex' CLI found in PATH."}
        chosen = agent.strip().lower() if agent and agent.lower() in agents else ("claude" if "claude" in agents else next(iter(agents)))
        bin_path = agents[chosen]

        ws_path = Path(workspace).expanduser()
        if not ws_path.exists() or not ws_path.is_dir():
            return {"ok": False, "status": "error", "error": f"Workspace directory not found: {ws_path}"}
        if not _is_path_in_safe_roots(ws_path):
            return {"ok": False, "status": "blocked", "error": f"Workspace outside SAFE_WORKSPACE_ROOTS: {ws_path}"}

        run_dir = ws_path
        worktree_created = False
        if use_worktree and (ws_path / ".git").exists():
            wt_dir = ws_path / ".skydive-worktrees" / f"wt_{int(time.time())}"
            wt_dir.parent.mkdir(parents=True, exist_ok=True)
            add = subprocess.run(
                ["git", "-C", str(ws_path), "worktree", "add", "--detach", str(wt_dir), "HEAD"],
                capture_output=True,
                text=True,
                timeout=20,
            )
            if add.returncode == 0:
                run_dir = wt_dir
                worktree_created = True

        cmd = (
            [bin_path, "-p", goal]
            if chosen == "claude"
            else [bin_path, "exec", goal]
        )
        proc = subprocess.Popen(
            cmd,
            cwd=str(run_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        deadline = time.monotonic() + max(5.0, float(timeout_s))
        cancelled = False
        timed_out = False
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                proc.terminate()
                break
            if time.monotonic() >= deadline:
                timed_out = True
                proc.terminate()
                break
            time.sleep(0.2)
        try:
            out, _ = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()

        diff_stat = ""
        if (run_dir / ".git").exists():
            ds = subprocess.run(
                ["git", "-C", str(run_dir), "diff", "--stat"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            diff_stat = (ds.stdout or "").strip()[:500]

        status = "cancelled" if cancelled else ("timeout" if timed_out else ("completed" if proc.returncode == 0 else "failed"))
        tail = (out or "").strip()[-1200:]
        summary = f"{chosen} {status}" + (f" ({diff_stat.splitlines()[-1]})" if diff_stat else "")
        with self._lock:
            self._runs += 1
            self._last_summary = summary[:160]
        return {
            "ok": status == "completed",
            "status": status,
            "agent": chosen,
            "workdir": str(run_dir),
            "worktree_created": worktree_created,
            "diff_stat": diff_stat,
            "output_tail": tail,
            "final_reply": summary,
            "total_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }
