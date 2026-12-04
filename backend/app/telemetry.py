"""Instrumentacion OpenTelemetry (OTLP) hacia OpenObserve.

Emite:
  - Trazas: una por peticion (FastAPI) + spans de cada consulta SQL (SQLAlchemy)
  - Metricas: app_http_requests (contador) y app_http_latency_ms (histograma)
              por endpoint, metodo y status code
  - Logs: evento estructurado por peticion y excepciones con stack trace
"""
import os
import time
import logging

from opentelemetry import trace, metrics
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

ENDPOINT = os.getenv("OPENOBSERVE_OTLP_ENDPOINT", "http://openobserve:5080/api/default")
HEADERS = {"Authorization": os.getenv("OPENOBSERVE_AUTH_HEADER", "")}

resource = Resource.create(
    {"service.name": "guitar-store-fastapi", "deployment.environment": "ec2"}
)

# ---------- TRAZAS ----------
tracer_provider = TracerProvider(resource=resource)
tracer_provider.add_span_processor(
    BatchSpanProcessor(
        OTLPSpanExporter(endpoint=f"{ENDPOINT}/v1/traces", headers=HEADERS)
    )
)
trace.set_tracer_provider(tracer_provider)

# ---------- METRICAS ----------
_reader = PeriodicExportingMetricReader(
    OTLPMetricExporter(endpoint=f"{ENDPOINT}/v1/metrics", headers=HEADERS),
    export_interval_millis=10000,
)
meter_provider = MeterProvider(resource=resource, metric_readers=[_reader])
metrics.set_meter_provider(meter_provider)
_meter = metrics.get_meter("guitar-backend")

request_counter = _meter.create_counter(
    "app_http_requests",
    unit="1",
    description="Peticiones HTTP por endpoint, metodo y status",
)
latency_hist = _meter.create_histogram(
    "app_http_latency_ms",
    unit="ms",
    description="Tiempo de respuesta por endpoint",
)

# ---------- LOGS ----------
_logger_provider = LoggerProvider(resource=resource)
_logger_provider.add_log_record_processor(
    BatchLogRecordProcessor(
        OTLPLogExporter(endpoint=f"{ENDPOINT}/v1/logs", headers=HEADERS)
    )
)
# El handler OTLP va en el logger raiz (como en tu version original):
# asi tambien viajan los logs de uvicorn. "guitar-backend" propaga hacia el
# raiz, por eso solo lleva un StreamHandler para la consola.
logging.getLogger().addHandler(
    LoggingHandler(level=logging.INFO, logger_provider=_logger_provider)
)
logging.getLogger().setLevel(logging.INFO)

logger = logging.getLogger("guitar-backend")
logger.setLevel(logging.INFO)
logger.addHandler(logging.StreamHandler())


def setup_telemetry(app, engine=None):
    """Se llama una vez, justo despues de crear la app FastAPI."""
    FastAPIInstrumentor.instrument_app(app)

    if engine is not None:
        SQLAlchemyInstrumentor().instrument(engine=engine)

    @app.middleware("http")
    async def observability_middleware(request, call_next):
        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        except Exception:
            logger.exception(
                "excepcion_no_controlada",
                extra={
                    "http_method": request.method,
                    "http_path": request.url.path,
                },
            )
            raise
        finally:
            ms = (time.perf_counter() - start) * 1000
            route = request.scope.get("route")
            endpoint = route.path if route else request.url.path
            attrs = {
                "http_method": request.method,
                "endpoint": endpoint,
                "status_code": str(status),
                "status_class": f"{status // 100}xx",
            }
            request_counter.add(1, attrs)
            latency_hist.record(ms, attrs)

            if status >= 500:
                level = logging.ERROR
            elif status >= 400:
                level = logging.WARNING
            else:
                level = logging.INFO

            ctx = trace.get_current_span().get_span_context()
            logger.log(
                level,
                "peticion_http",
                extra={
                    **attrs,
                    "latency_ms": round(ms, 2),
                    "client_ip": request.client.host if request.client else "",
                    "trace_id": format(ctx.trace_id, "032x") if ctx.is_valid else "",
                },
            )

    logger.info("telemetria_iniciada", extra={"service": "guitar-backend"})