#!/usr/bin/env python3
"""
Interactive LLM-driven agentic client for the MCP-style server.

New features:
- REPL: ask natural-language questions like: "what is the status of my checkout service?"
- Slash/colon commands to tweak context on the fly (:set service payments, :tools, :defaults, :quit)
- One-shot mode via --ask "question" (keeps original behavior if you want)
- Clean separation between: message building, agent loop, and I/O

Behavior:
- Discover tools from /rpc (tools.list)
- Give the catalog + question/goal to the model
- Model chooses which tool to call next (k8s.* / metrics.* / traces.* / config.* / deployments.*)
- Execute tool calls, stream observations back to the model, iterate until it returns a final explanation

Env (also overridable in-REPL via :set):
  RPC_URL       (default http://127.0.0.1:5050/rpc)
  OPENAI_API_KEY (required for LLM; if missing, runs a minimal fallback)
  OPENAI_MODEL  (default gpt-4o-mini)
  SERVICE       (default "checkout")
  NAMESPACE     (default "default")
  SINCE_MINS    (default 120)

Commands inside REPL:
  :help                 Show help
  :quit / :q            Exit
  :tools                Print available tool names
  :defaults             Show current defaults (service/namespace/since)
  :set <k> <v>          Set SERVICE/NAMESPACE/SINCE_MINS/OPENAI_MODEL (e.g., :set service payments)
  :env                  Show important environment variables

Example questions:
  what is the status of my checkout service?
  show failing pods in namespace staging
  summarize errors and probable cause for service payments in the last 45 minutes

"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional
import textwrap

import requests

# Optional readline for nicer CLI UX (history, arrows). Works on macOS/Linux.
try:
    import readline  # noqa
except Exception:  # pragma: no cover
    readline = None

# OpenAI SDK v1 (compatible with "from openai import OpenAI")
try:
    from openai import OpenAI
except Exception:  # pragma: no cover
    OpenAI = None

# ---------------------------
# Config / Globals
# ---------------------------
RPC_URL = os.getenv("RPC_URL", "http://127.0.0.1:5050/rpc")
DEFAULT_SERVICE = os.getenv("SERVICE", "checkout")
DEFAULT_NAMESPACE = os.getenv("NAMESPACE", "default")
DEFAULT_SINCE_MINS = int(os.getenv("SINCE_MINS", "120"))
DEFAULT_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

STEP_LIMIT = 6
OBS_TRIM = 4000
TIMEOUT_S = 20

# ---------------------------
# JSON-RPC helper
# ---------------------------

def rpc(method: str, params: Optional[dict] = None, id_: int = 1) -> Any:
    r = requests.post(
        RPC_URL,
        json={"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}},
        timeout=TIMEOUT_S,
    )
    r.raise_for_status()
    resp = r.json()
    if "error" in resp:
        raise RuntimeError(resp["error"])  # includes code/message
    return resp["result"]


def get_tools_catalog() -> List[Dict[str, Any]]:
    return rpc("tools.list", id_=1)


# ---------------------------
# LLM helpers
# ---------------------------

def llm_available() -> bool:
    return (OpenAI is not None) and bool(os.getenv("OPENAI_API_KEY"))


def llm_chat(messages: List[Dict[str, str]], temperature: float = 0.2) -> str:
    """Return raw model content (expected to be JSON with {call:{...}} or {final:"..."}).
    If LLM is not available, return a deterministic fallback first step.
    """
    if not llm_available():
        return json.dumps(
            {
                "call": {
                    "method": "k8s.listProblemPods",
                    "params": {"namespace": CURRENT["namespace"], "limit": 10},
                }
            }
        )

    client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
    model = CURRENT.get("model", DEFAULT_MODEL)
    resp = client.chat.completions.create(model=model, messages=messages, temperature=temperature)
    return resp.choices[0].message.content.strip()


# ---------------------------
# Agent message builder
# ---------------------------

def build_system_messages(tools: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    system = {
        "role": "system",
        "content": (
            "You are a planning agent with tools. ALWAYS respond as JSON only, no prose. "
            "Allowed response shapes:\n"
            ' - {"call": {"method": "<toolName>", "params": {...}}}\n'
            ' - {"final": {"summary": "...", "evidence": {...}, "probableCause": "...", "blastRadius": "...", "safeNextStep": "...", "confidence": "..."}}\n'
            "For final responses, structure as JSON with these exact keys: summary, evidence, probableCause, blastRadius, safeNextStep, confidence. "
            "Plan iteratively (decide -> act -> observe -> revise). Use at most 6 tool calls. "
            "Cite at least one metric delta or k8s event/log in the final narrative. "
            "If a tool returns empty, adjust your plan."
        ),
    }
    catalog = {"role": "system", "content": "TOOLS_CATALOG:\n" + json.dumps(tools, indent=2)}
    return [system, catalog]


def make_defaults(since_mins: int) -> Dict[str, str]:
    since_iso = (datetime.utcnow() - timedelta(minutes=since_mins)).isoformat() + "Z"
    return {
        "namespace": CURRENT["namespace"],
        "service": CURRENT["service"],
        "since": since_iso,
    }


def make_user_message(question: str, defaults: Dict[str, str]) -> Dict[str, str]:
    """Provide the question + defaults.
    The agent should use the question as the goal in context of the available tools.
    """
    payload = {
        "question": question,
        "defaults": defaults,
        "instructions": (
            "Investigate and answer the question using tools as needed. Prefer read-only queries. "
            "When done, return a JSON response with this structure: "
            '{"final": {"summary": "brief overview", "evidence": {"pod": {...}, "recentDeployment": {...}}, '
            '"probableCause": "why this happened", "blastRadius": "impact scope", '
            '"safeNextStep": "recommended action", "confidence": "High/Medium/Low"}}'
        ),
    }
    return {"role": "user", "content": json.dumps(payload, indent=2)}


# ---------------------------
# Observation formatter
# ---------------------------

def format_observation(tool: str, params: dict, result: Any) -> str:
    try:
        text = json.dumps(result)[:OBS_TRIM]
    except Exception:
        text = str(result)[:OBS_TRIM]
    return f"OBSERVATION for {tool} with {params}:\n{text}"


# ---------------------------
# Agent core loop (single question)
# ---------------------------

def run_agent_once(question: str, step_limit: int = STEP_LIMIT) -> None:
    tools = get_tools_catalog()
    tool_names = {t.get("name") for t in tools}

    defaults = make_defaults(CURRENT["since_mins"])  # uses CURRENT state

    messages: List[Dict[str, str]] = []
    messages.extend(build_system_messages(tools))
    messages.append(make_user_message(question, defaults))

    print("\n== Question ==\n" + question)
    print("\n== Running agent loop ==\n")

    observations = 0
    next_id = 10

    while observations < step_limit:
        model_out = llm_chat(messages)

        # Parse tool call or final
        call_spec: Optional[dict] = None
        final_data: Optional[Any] = None
        try:
            parsed = json.loads(model_out)
            if isinstance(parsed, dict) and "call" in parsed:
                call_spec = parsed["call"]
            elif isinstance(parsed, dict) and "final" in parsed:
                final_data = parsed["final"]  # This is now the dict, not string
            else:
                final_data = model_out
        except Exception:
            final_data = model_out

        if final_data is not None:
            pretty_print_final(final_data)  # Pass the data directly
            return

        if not call_spec:
            print("Model did not return a tool call or final text. Stopping.")
            print(model_out)
            return

        method = call_spec.get("method")
        params = call_spec.get("params", {}) or {}

        if method not in tool_names:
            obs_text = f"Tool '{method}' is not available. Available: {sorted(n for n in tool_names if n)}"
            messages.append({"role": "system", "content": obs_text})
            continue

        try:
            result = rpc(method, params, id_=next_id)
        except Exception as e:
            result = {"error": f"tool call failed: {e}"}
        next_id += 1

        obs = format_observation(method, params, result)
        messages.append({"role": "system", "content": obs})
        print(f"[step {observations + 1}] {method} -> ok")
        observations += 1

    # out of steps — ask for final once
    messages.append({"role": "system", "content": "You have reached the step limit. Return a 'final' JSON now."})
    final = llm_chat(messages)
    try:
        parsed = json.loads(final)
        if isinstance(parsed, dict) and "final" in parsed:
            print("=== FINAL ANSWER ===")
            print(parsed["final"].strip())
            return
    except Exception:
        pass

    print("=== FINAL (fallback) ===")
    print(final)



def pretty_print_final(final_data):
    """Pretty print the final answer with colors and formatting"""
    
    # ANSI color codes
    BLUE = '\033[94m'
    GREEN = '\033[92m'
    YELLOW = '\033[93m'
    RED = '\033[91m'
    PURPLE = '\033[95m'
    CYAN = '\033[96m'
    BOLD = '\033[1m'
    END = '\033[0m'
    
    try:
        # Handle both string and dict inputs
        if isinstance(final_data, str):
            data = json.loads(final_data.replace("'", '"'))
        else:
            data = final_data
            
        print(f"\n{BOLD}{BLUE}=== 🧩 FINAL ANSWER ==={END}\n")

        if isinstance(data, dict):
            if "summary" in data:
                print(f"{BOLD}{GREEN}📋 Summary:{END}")
                print(f"  {data['summary']}\n")

            if "evidence" in data:
                print(f"{BOLD}{CYAN}🔍 Evidence:{END}")
                evidence = data["evidence"]
                
                # Pod evidence
                if "pod" in evidence and evidence["pod"]:
                    pod = evidence["pod"]
                    status_color = RED if pod.get('restarts', 0) > 0 else GREEN
                    print(f"  {YELLOW}•{END} Pod: {BOLD}{pod.get('name', 'N/A')}{END}")
                    print(f"    Status: {status_color}{pod.get('phase', 'Unknown')}{END}")
                    print(f"    Restarts: {RED if pod.get('restarts', 0) > 0 else GREEN}{pod.get('restarts', 0)}{END}")
                    if pod.get('reason'):
                        print(f"    Reason: {YELLOW}{pod.get('reason')}{END}")
                    if pod.get('logs'):
                        print(f"    Logs: {pod.get('logs')[:100]}...")
                
                # Deployment evidence
                if "recentDeployment" in evidence and evidence["recentDeployment"]:
                    dep = evidence["recentDeployment"]
                    print(f"  {YELLOW}•{END} Deployment: v{dep.get('version')} by {PURPLE}{dep.get('author')}{END}")
                    if dep.get('timestamp'):
                        print(f"    Time: {dep.get('timestamp')}")
                    if dep.get('notes'):
                        print(f"    Notes: {dep.get('notes')}")
                
                print()

            if "probableCause" in data:
                print(f"{BOLD}{RED}⚠️  Probable Cause:{END}")
                cause_text = textwrap.fill(data['probableCause'], 80)
                print(textwrap.indent(cause_text, "  "))
                print()

            if "blastRadius" in data:
                print(f"{BOLD}{YELLOW}🌐 Blast Radius:{END}")
                radius_text = textwrap.fill(data['blastRadius'], 80)
                print(textwrap.indent(radius_text, "  "))
                print()

            if "safeNextStep" in data:
                print(f"{BOLD}{GREEN}🛠️  Safe Next Step:{END}")
                step_text = textwrap.fill(data['safeNextStep'], 80)
                print(textwrap.indent(step_text, "  "))
                print()

            if "confidence" in data:
                confidence = data['confidence']
                conf_color = GREEN if confidence.lower() == 'high' else YELLOW if confidence.lower() == 'medium' else RED
                print(f"{BOLD}✅ Confidence:{END} {conf_color}{confidence}{END}\n")

        else:
            print(final_data)

    except Exception as e:
        # Fallback: raw output
        print(f"{BOLD}{BLUE}=== FINAL ANSWER ==={END}")
        print(final_data)
        print(f"\n{RED}(Error formatting: {e}){END}")

# ---------------------------
# REPL
# ---------------------------

def print_banner() -> None:
    print("Agentic CLI — ask about your services. Type :help for commands.\n")
    show_defaults()


def show_defaults() -> None:
    d = {
        "RPC_URL": RPC_URL,
        "SERVICE": CURRENT["service"],
        "NAMESPACE": CURRENT["namespace"],
        "SINCE_MINS": CURRENT["since_mins"],
        "OPENAI_MODEL": CURRENT.get("model", DEFAULT_MODEL),
        "LLM": "enabled" if llm_available() else "disabled (using fallback)",
    }
    print("Defaults:")
    for k, v in d.items():
        print(f"  {k}: {v}")
    print()


def cmd_set(tokens: List[str]) -> None:
    if len(tokens) < 3:
        print("Usage: :set <SERVICE|NAMESPACE|SINCE_MINS|OPENAI_MODEL> <value>")
        return
    key = tokens[1].lower()
    val = " ".join(tokens[2:])
    if key == "service":
        CURRENT["service"] = val
    elif key == "namespace":
        CURRENT["namespace"] = val
    elif key in ("since", "since_mins"):
        try:
            CURRENT["since_mins"] = max(1, int(val))
        except ValueError:
            print("SINCE_MINS must be an integer")
            return
    elif key in ("openai_model", "model"):
        CURRENT["model"] = val
    else:
        print("Unknown key. Allowed: SERVICE, NAMESPACE, SINCE_MINS, OPENAI_MODEL")
        return
    print("Updated.")
    show_defaults()


def repl() -> None:
    print_banner()
    while True:
        try:
            line = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nBye!")
            return

        if not line:
            continue

        if line.startswith(":"):
            tokens = line.split()
            cmd = tokens[0].lower()
            if cmd in (":quit", ":q"):
                print("Bye!")
                return
            elif cmd == ":help":
                print(
                    "Commands:\n"
                    "  :help                         Show this help\n"
                    "  :quit / :q                    Exit\n"
                    "  :tools                        Print available tool names\n"
                    "  :defaults                     Show current defaults\n"
                    "  :set <K> <V>                 Set SERVICE/NAMESPACE/SINCE_MINS/OPENAI_MODEL\n"
                    "  :env                          Show key environment vars\n"
                )
            elif cmd == ":defaults":
                show_defaults()
            elif cmd == ":env":
                for k in ["RPC_URL", "OPENAI_MODEL", "SERVICE", "NAMESPACE", "SINCE_MINS"]:
                    print(f"{k}={os.getenv(k, '')}")
                print()
            elif cmd == ":set":
                cmd_set(tokens)
            elif cmd == ":tools":
                try:
                    tools = get_tools_catalog()
                    names = [t.get("name") for t in tools]
                    print("Tools:")
                    for n in names:
                        print(f"  - {n}")
                    print()
                except Exception as e:
                    print(f"Error fetching tools: {e}")
            else:
                print("Unknown command. Type :help")
            continue

        # Regular question
        run_agent_once(line)


# ---------------------------
# Entry point
# ---------------------------
CURRENT = {
    "service": DEFAULT_SERVICE,
    "namespace": DEFAULT_NAMESPACE,
    "since_mins": DEFAULT_SINCE_MINS,
    "model": DEFAULT_MODEL,
}


def main() -> None:
    parser = argparse.ArgumentParser(description="Interactive agentic CLI for MCP server")
    parser.add_argument("--ask", help="Ask a single question and exit (one-shot mode)")
    parser.add_argument("--no-repl", action="store_true", help="Do not start REPL after one-shot")
    args = parser.parse_args()

    if args.ask:
        run_agent_once(args.ask)
        if args.no_repl:
            return

    repl()


if __name__ == "__main__":
    main()
