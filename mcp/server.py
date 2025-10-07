import datetime
from flask import Flask, request, jsonify
import os
import json
from kubernetes import client, config
from kubernetes.client.rest import ApiException

app = Flask(__name__)

ROOT = os.path.dirname(__file__)

with open(os.path.join(ROOT, "tools_catalog.json")) as f:
       TOOLS_CATALOG = json.load(f)

with open(os.path.join(ROOT, "fixtures", "deployments.json")) as f:
        DEPLOYS = json.load(f)

with open(os.path.join(ROOT, "fixtures", "metrics.json")) as f:
        METRICS = json.load(f)

with open(os.path.join(ROOT, "fixtures", "traces.json")) as f:
        TRACES = json.load(f)

with open(os.path.join(ROOT, "fixtures", "config_diff.json")) as f:
        CONFIG_DIFF = json.load(f)


config.load_config()
k8s_client = client.CoreV1Api()

#helpers

def rpc_ok(id_, result):
    return jsonify({"jsonrpc": "2.0", "id": id_, "result": result})

def rpc_error(id_, code, message, http_status: int):
       payload = {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}
       return jsonify(payload, http_status if http_status is not None else 400)



#k8s functions

def listProblemPods(namespace: str, limit: int) -> list[dict]:
        
        try:
                if namespace:
                        pods = k8s_client.list_namespaced_pod(namespace=namespace, limit=limit)
                else:
                        pods = k8s_client.list_pod_for_all_namespaces(limit=limit)

                problem_pods = []
                for pod in pods.items:
                        print(pod.metadata)
                        print(pod.status.phase) 
                        phase = pod.status.phase.strip()
                        container_status = (pod.status.container_statuses or [None])[0]
                        restarts = getattr(container_status, 'restart_count', 0)
                        
                        reason = ''
                        if container_status and container_status.state:
                                if container_status.state.waiting and container_status.state.waiting.reason:
                                        reason = container_status.state.waiting.reason
                                elif container_status.state.terminated and container_status.state.terminated.reason:
                                        reason = container_status.state.terminated.reason
                                
                                if phase != 'Running' or restarts > 0:

                                    problem_pods.append({
                                            'name': pod.metadata.name,
                                            'namespace': pod.metadata.namespace,
                                            'phase': phase,
                                            'reason': reason,
                                            'restarts': restarts
                                    })
                return problem_pods
        except ApiException as e:
                print(f"Exception while calling CoreV1API: {e}")
                return []
        

def get_pod_details(namespace: str, pod: str, log_tail: int=120) -> dict:
        try:
               events: list[dict] = []

               ev = k8s_client.list_namespaced_event(namespace=namespace, field_selector=f"involved_object.name={pod}")

               for e in (ev.items or [])[-20]:
                       ts = getattr(e, "last_timestamp", None) or getattr(e, "first_timestamp", None) or getattr(e, "event_time", None)
                       events.append({
                               'ts': str(ts),
                               'reason': getattr(e, "reason", "") or "",
                               'message': getattr(e, "message", "")[:500]
                       })
 
        
        except ApiException:
                events = []

        
        try:
                pod_obj = k8s_client.read_namespaced_pod(namespace=namespace, name=pod)
        except ApiException as e:
                return {"error": f"Exception reading pod {pod} in namespace {namespace}: {e}"}
        
        cs = (pod_obj.status.container_statuses or [None])[0]
        restarts = int(getattr(cs, "restart_count", 0) or 0)

        waiting_reason = terminated_reason = None
        exit_code = None
        if cs and cs.state:
            if cs.state.waiting and cs.state.waiting.reason:
                waiting_reason = cs.state.waiting.reason
            if cs.state.terminated:
                terminated_reason = cs.state.terminated.reason
                exit_code = cs.state.terminated.exit_code
            if (not terminated_reason) and cs.last_state and cs.last_state.terminated:
                terminated_reason = cs.last_state.terminated.reason
                exit_code = exit_code or cs.last_state.terminated.exit_code

        derived = {
            "oomKilled": (terminated_reason == "OOMKilled"),
            "imagePullError": waiting_reason in ("ImagePullBackOff", "ErrImagePull"),
            "probeFailures": sum(
                1 for e in events
                if "Probe" in e["reason"] or "Unhealthy" in e["reason"] or "failed" in e["message"].lower()
            )
        }

    # Logs (tail)
        container_name = (pod_obj.spec.containers or [None])[0].name if (pod_obj.spec and pod_obj.spec.containers) else None
        logs_text = ""
        if container_name:
            try:
                logs_text = k8s_client.read_namespaced_pod_log(
                    name=pod,
                    namespace=namespace,
                    container=container_name,
                    tail_lines=log_tail,
                    since_seconds=3600,
                    timestamps=False
                ) or ""
            except ApiException as e:
                logs_text = f"log error: {e}"

        # logs_text = redact(logs_text)

        return {
            "ns": namespace,
            "pod": pod,
            "containerStatuses": [{
                "name": container_name or "",
                "restarts": restarts,
                "waitingReason": waiting_reason,
                "terminatedReason": terminated_reason,
                "exitCode": exit_code,
            }],
            "events": events,
            "logs": {"container": container_name or "", "text": logs_text, "truncated": True},
            "derived": derived
        }
        

# routes

@app.post('/rpc')
def rpc():
       try:
        payload = request.get_json(force=True, silent=False)
        method = payload.get("method")
        params = payload.get("params")
        req_id = payload.get("id")
       except:
              return rpc_error(None, -32700, "parse error")


       try:
        
            if method == "tools.list":
                return rpc_ok(req_id, TOOLS_CATALOG)
            
            #k8s tools
            if method == "k8s.listProblemPods":
                namespace = params.get("namespace")
                limit = int(params.get("limit"))
                return rpc_ok(req_id, listProblemPods(namespace, limit))

            if method == "k8s.getPodDetails":
                namespace = params.get("namespace")
                pod = params.get("pod")
                log_tail = int(params.get("logTailLines", 120))
                if not namespace or not pod:
                    return rpc_error(req_id, -32602, "namespace and pod are required")
                if log_tail < 10 or log_tail > 1000:
                    return rpc_error(req_id, -32602, "logTailLines must be between 10 and 1000")
                return rpc_ok(req_id, get_pod_details(namespace, pod, log_tail))
        
                # ---- Fixture-backed tools ----
            if method == "deployments.listRecentChanges":
                service = params.get("service")
                since = params.get("since")
                lim = int(params.get("limit", 5))
                items = [d for d in DEPLOYS if (service is None or d.get("service") == service)]
                if since:
                    try:
                        ts = datetime.fromisoformat(since.replace("Z", "+00:00"))
                        items = [d for d in items if datetime.fromisoformat(d["ts"].replace("Z", "+00:00")) >= ts]
                    except Exception:
                        pass
                items = sorted(items, key=lambda d: d["ts"], reverse=True)[:max(1, min(lim, 50))]
                return rpc_ok(req_id, items)

            if method == "metrics.getErrors":
                service = params.get("service")
                if not service:
                    return rpc_error(req_id, -32602, "service is required")
                data = METRICS.get(service)
                if not data:
                    return rpc_error(req_id, -32004, f"No metrics for service={service}", http_status=404)
                out = dict(data)
                out["window"] = params.get("window", "15m")
                out["baselineWindow"] = params.get("baseline", "60m")
                return rpc_ok(req_id, out)

            if method == "traces.sampleErrors":
                service = params.get("service")
                if not service:
                    return rpc_error(req_id, -32602, "service is required")
                limit = int(params.get("limit", 1))
                arr = TRACES.get(service, [])
                return rpc_ok(req_id, arr[:max(1, min(limit, 50))])

            if method == "config.getDiff":
                service = params.get("service")
                if not service:
                    return rpc_error(req_id, -32602, "service is required")
                data = CONFIG_DIFF.get(service)
                if not data:
                    return rpc_error(req_id, -32005, f"No config diff for service={service}", http_status=404)
                return rpc_ok(req_id, data)

       except ApiException as e:
            return rpc_error(req_id, -32010, f"Kubernetes API error: {e}", http_status=502)
       except Exception as e:
            return rpc_error(req_id, -32603, f"Server error: {e}", http_status=500)
                  
if __name__ == '__main__':
    app.run(host="127.0.0.1", port=int(os.getenv("PORT", "5050")), debug=True)

# @app.route('/api/k8s/problem-pods')
# def get_problem_pods():
#         namespace = request.args.get('namespace')
#         limit = request.args.get('limit', '10')

#         result = listProblemPods(namespace, int(limit))
        # return jsonify(result)



