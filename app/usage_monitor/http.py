import hmac
import json
import queue
import select
import socket
import sqlite3
import time
import threading
import urllib.parse
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from .common import timestamp
from . import __version__
from .metadata import assign_project
from .pricing import estimate_kind
from .query_cache import QueryCancelled, request_scope
from .limits import ResourceLimitError
from .tiers import TIER_KEYS


def integer(value,default,low=0,high=1000):
    result=int(value) if value is not None else default
    if not low<=result<=high:
        raise ValueError(f"integer must be between {low} and {high}")
    return result


class Server(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self,address,service,token,origins=()):
        self.service,self.token,self.origins=service,token,set(origins)
        self.stopping=False
        self.connection_slots=threading.BoundedSemaphore(service.limits.http_connections)
        self.query_slots=threading.BoundedSemaphore(service.limits.concurrent_statistics_queries)
        self.window_slots=threading.BoundedSemaphore(service.limits.concurrent_window_queries)
        super().__init__(address,Handler)

    def get_request(self):
        request,address=super().get_request();request.settimeout(15)
        return request,address

    def process_request(self,request,address):
        if not self.connection_slots.acquire(blocking=False):
            try:request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            finally:self.shutdown_request(request)
            return
        try:super().process_request(request,address)
        except BaseException:
            self.connection_slots.release();raise

    def process_request_thread(self,request,address):
        try:super().process_request_thread(request,address)
        finally:self.connection_slots.release()


class Handler(BaseHTTPRequestHandler):
    protocol_version="HTTP/1.1"
    server_version="CodexUsage/"+__version__

    def handle(self):
        try:super().handle()
        except (ConnectionResetError,ConnectionAbortedError,BrokenPipeError):
            # Qt may close a keep-alive socket while the next request is pending.
            self.close_connection=True

    def log_message(self,format,*args):
        # Do not log authorization headers, user paths, or SSE query strings.
        pass

    def allowed(self):
        port=self.server.server_port
        if self.headers.get("Host") not in (f"127.0.0.1:{port}",f"localhost:{port}"):
            self.reply(403,{"error":{"code":"host_not_allowed"}});return False
        origin=self.headers.get("Origin")
        own={f"http://127.0.0.1:{port}",f"http://localhost:{port}"}
        if origin and origin not in self.server.origins|own:
            self.reply(403,{"error":{"code":"origin_not_allowed"}});return False
        if self.command=="OPTIONS":return True
        provided=self.headers.get("Authorization","")
        if not hmac.compare_digest(provided,"Bearer "+self.server.token):
            self.reply(401,{"error":{"code":"authentication_required"}});return False
        return True

    def cors(self):
        origin=self.headers.get("Origin")
        port=self.server.server_port
        allowed=self.server.origins|{f"http://127.0.0.1:{port}",f"http://localhost:{port}"}
        if origin and origin in allowed:
            self.send_header("Access-Control-Allow-Origin",origin)
            self.send_header("Vary","Origin")

    def reply(self,status,data):
        body=json.dumps(data,ensure_ascii=False,allow_nan=False,separators=(",",":")).encode()
        self.send_response(status)
        self.send_header("Content-Type","application/json; charset=utf-8")
        self.send_header("Content-Length",str(len(body)))
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.cors();self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        if not self.allowed():return
        self.send_response(204);self.cors()
        self.send_header("Access-Control-Allow-Methods","GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers","Authorization, Content-Type")
        self.send_header("Content-Length","0");self.end_headers()

    def do_GET(self):
        # Test once per short interval. No consuming reads on the HTTP socket.
        next_check=0
        def disconnected():
            nonlocal next_check
            if self.server.stopping:return True
            now=time.monotonic()
            if now<next_check:return False
            next_check=now+.02
            try:
                readable,_,_=select.select([self.connection],[],[],0)
                return bool(readable) and not self.connection.recv(1,socket.MSG_PEEK)
            except (OSError,ValueError):
                return True
        with request_scope(disconnected):self.dispatch()
    def do_POST(self):self.dispatch()

    def dispatch(self):
        if not self.allowed():return
        acquired=None
        try:
            parsed=urllib.parse.urlsplit(self.path)
            route=urllib.parse.unquote(parsed.path).strip("/").split("/")
            args={k:v[-1] for k,v in urllib.parse.parse_qs(parsed.query,keep_blank_values=True).items()}
            if route[:2]!=["api","v1"]:raise KeyError("endpoint not found")
            path=route[2:]
            window=((path[:1]==["threads"] and len(path)==3 and path[2]=="summary")
                    or path==["speed","throughput"] and args.get("scope")=="latest")
            statistical=(path[:1] in (["overview"],["usage"],["models"],["responses"],["routing"],["reconciliation"]) or
                         path in (["threads"],["model-choices"],["dashboard"],["account","overview"]) or
                         path in (["account","analysis"],["account","checkpoints"]) or
                         path in (["speed","summary"],["speed","daily"],["speed","intervals"],["speed","throughput"]) or
                         path[:1]==["threads"] and (len(path)==2 or path[2:]==["responses"]))
            if self.command=="GET" and (statistical or window):
                slots=self.server.window_slots if window else self.server.query_slots
                if not slots.acquire(timeout=.10):
                    raise ResourceLimitError("statistics query capacity reached; retry later")
                acquired=slots
            payload={}
            if self.command=="POST":
                if self.headers.get("Transfer-Encoding"):
                    raise ValueError("chunked request bodies are not supported")
                size=integer(self.headers.get("Content-Length"),0,0,65536)
                if size:
                    payload=json.loads(self.rfile.read(size))
                if not isinstance(payload,dict):raise ValueError("JSON body must be an object")
            service=self.server.service
            if path in (["overview"],["usage"],["account"],["account","analysis"],["memory","codex"],["memory","monitor"],["speed","throughput"]):
                service.activity.activate('statistics_view')
            store,queries=service.store,service.query
            limit=integer(args.get("limit"),100,1,1000)
            offset=integer(args.get("offset"),0,0,10000000)
            filters={k:args[k] for k in ("from","to","model","project_id","pricing","thread_id","turn_id") if k in args}
            if "usage_id" in args:
                if not args["usage_id"] or not (path in (["responses"],["routing"]) or
                        (path==["speed","throughput"] and args.get("scope")=="response")):
                    raise ValueError("usage_id requires a response query")
                filters["usage_id"]=args["usage_id"]
            if "tier" in args:
                supports_tier=(path in (["usage"],["overview"],["models"],["responses"],["routing"],["dashboard"])
                    or (path==["speed","throughput"] and args.get('scope')!='latest')
                    or (path[:1]==["threads"] and path[2:]==["responses"]))
                if not supports_tier:raise ValueError("tier filtering is unavailable for this view")
                if args["tier"] not in TIER_KEYS:raise ValueError("unknown tier filter")
                filters['tier']=args['tier']
            filters["include_children"]=args.get("include_children","false" if filters.get('thread_id') else "true")=="true"
            estimate_kind(filters.get('pricing','official'))
            filters['pricing']='official'
            if self.command=="GET":
                speed_path=path in (["speed","summary"],["speed","daily"],["speed","intervals"])
                if path==["health"]:result=service.health()
                elif path==["dashboard"]:
                    for name in ('all_time','include_children','complete'):
                        if name in args and args[name] not in ('true','false'):
                            raise ValueError(name+' must be true or false')
                    all_time=args.get('all_time')=='true'
                    if all_time and (args.get('from') or args.get('to')):
                        raise ValueError("all_time cannot be combined with date bounds")
                    size=integer(args.get("limit"),5,1,100)
                    with store.read_snapshot():
                        view=service.dashboard.report(filters,size,offset,all_time=all_time,
                                                      complete=args.get('complete')=='true')
                        result={**view,'version':__version__,'health':service.dashboard_status()}
                elif path==["compact"]:result=service.compact()
                elif path==["model-choices"]:result=queries.model_choices()
                elif path==["reconciliation"]:
                    if any(k in args for k in ('thread_id','turn_id','project_id','model','include_children')):
                        raise ValueError("reconciliation is global; only time and status filters are supported")
                    result=service.reconciliation.report({**filters,'status':args.get('status')},limit,offset)
                elif path in (["overview"],["usage"],["models"]):
                    grouping = "model" if path == ["models"] else args.get("group_by")
                    result = queries.summary(filters,grouping,limit,offset)


                elif path==["storage"]:result={"query_cache":service.cache.status(),"speed_history":{"interval_summaries":store.one("SELECT count(*) n FROM speed_intervals")["n"]}}
                elif path==["speed","throughput"]:
                    include_summary=args.get('include_summary','true')
                    if include_summary not in ('true','false'):
                        raise ValueError('include_summary must be true or false')
                    result=service.throughput.report(filters,args.get('scope','turn'),limit,offset,
                        include_summary=include_summary=='true')
                    # Already-running desktop bridges pass "overall" through but
                    # whitelist the fields of items[0]. Project from this same
                    # snapshot without mutating any cached report.
                    if result['scope']=='latest' and result['items']:
                        result={**result,'overall':{**result['overall'],
                            'latest_tiers':result['items'][0]['tiers']}}
                elif path==["projects"]:result=queries.projects()
                elif path==["threads"]:
                    if args.get('include_children','true') not in ('true','false'):
                        raise ValueError('include_children must be true or false')
                    result=queries.thread_list(limit,offset,args.get("project_id"),args.get('include_children')!='false')
                elif path==["responses"]:result=queries.responses(filters,limit,offset)
                elif path==["routing"]:result=service.routing.report(filters,args.get('routing_status'),limit,offset,args.get('scope','response'))
                elif path==["pricing","rules"]:result=queries.price_rules()
                elif path==["pricing","status"]:
                    result=service.pricing.card.status()
                    if service.pricing.context_error:
                        result['errors']={**result['errors'],'context':service.pricing.context_error}
                elif path==["issues"]:result={"items":store.rows("SELECT * FROM issues ORDER BY last_seen DESC LIMIT ? OFFSET ?",(limit,offset))}
                elif len(path)>=2 and path[0]=="threads":
                    tid=path[1]
                    if not store.one("SELECT id FROM threads WHERE id=?",(tid,)):raise KeyError("thread not found")
                    if len(path)==2:
                        pricing = filters["pricing"]
                        result = queries.thread_detail(tid,filters["include_children"],pricing)
                    elif path[2:]==["summary"]:result=queries.thread_summary(tid)
                    elif path[2:]==["responses"]:result=queries.responses({**filters,"thread_id":tid},limit,offset)
                    else:raise KeyError("endpoint not found")
                else:raise KeyError("endpoint not found")
                if speed_path and args.get('project_id'):
                    result={**result,'scope_project_id':args['project_id'],'scope_basis':'interval_end_assignment'}
                self.reply(200,result)
            else:

                if path==["cache","clear"]:result=service.cache.clear()
                elif path==["storage","policy"]:result=service.storage_policy.update(payload)
                elif len(path)==3 and path[0]=="threads":
                    tid=path[1]
                    if path[2]=="assignment":
                        result=assign_project(store,tid,payload.get("project_id"),payload.get("mode"),
                                              timestamp(payload.get("effective_from")),payload.get("change_id"))
                    else:raise KeyError("endpoint not found")
                else:raise KeyError("endpoint not found")
                self.reply(202 if result.get("accepted") else 200,result)
        except QueryCancelled:self.close_connection=True
        except KeyError as exc:self.reply(404,{"error":{"code":"not_found","message":str(exc)}})
        except ResourceLimitError as exc:self.reply(429,{"error":{"code":"resource_limit","message":str(exc)}})
        except (ValueError,TypeError,sqlite3.IntegrityError) as exc:
            self.reply(400,{"error":{"code":"invalid_request","message":str(exc)[:300]}})
        except (BrokenPipeError,ConnectionResetError,ConnectionAbortedError,socket.timeout):pass
        except Exception:
            self.reply(500,{"error":{"code":"internal_error"}})
        finally:
            if acquired is not None:acquired.release()

