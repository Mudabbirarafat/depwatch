"""HTTP API.

The point of the whole pipeline is /analyse: POST a manifest, get back a risk
report. Everything upstream exists so that this can answer in milliseconds
from the warehouse instead of crawling two APIs per request.

Manifest ranges are resolved against the versions a package has actually
published, so the report describes the version *you* would install rather than
the package's newest release. Scoring against latest is the understated-risk
case: it tells someone pinned to express@4.17.1 that they are fine because
express 5.3.0 is clean.

Packages the warehouse has never seen are reported as `unknown` rather than
fetched inline. A request that fans out to npm and OSV would be slow,
rate-limited and unpredictable; ingestion is a scheduled job, and saying "I
have not ingested this yet" is more honest than timing out.
"""

import contextlib
import logging
from datetime import datetime
from pathlib import Path

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select

from depwatch import gates, logs, ranges, ratelimit
from depwatch import refresh as refresh_module
from depwatch.auth import require_token
from depwatch.db import session_scope
from depwatch.models import Advisory, IngestRun, Package
from depwatch.risk import score_package
from depwatch.scores import scoring_row
from depwatch.seed import prepare_schema, spawn_seed
from depwatch.sources import normalise_name

log = logging.getLogger("depwatch.api")

# The dashboard is a React build that lands here from `frontend/`. It is not in
# the repository - it is generated - so a source checkout has nothing in this
# directory until the frontend has been built, and the Docker image builds it
# in an earlier stage.
WEB_DIR = Path(__file__).parent / "web"
INDEX = WEB_DIR / "index.html"
ASSETS = WEB_DIR / "assets"


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    logs.configure()
    # The schema is created before the port opens, because /healthz counts
    # rows and cannot answer on a database with no tables.
    prepare_schema()
    # Seeding, by contrast, runs in the background: blocking startup on two
    # external APIs would make the platform wait a minute for a health check
    # that cannot answer yet, which looks like a failed deploy.
    task = spawn_seed()
    yield
    task.cancel()
    with contextlib.suppress(BaseException):
        await task


app = FastAPI(
    lifespan=lifespan,
    title="depwatch",
    description="Dependency health and supply-chain risk.",
    version="0.3.0",
)

@app.middleware("http")
async def enforce_rate_limit(request: Request, call_next):
    """Turn away a client that is asking faster than the limit allows.

    Written as middleware rather than a route dependency so a route added
    later is covered by default instead of being remembered about.
    """
    if request.url.path in ratelimit.EXEMPT_PATHS:
        return await call_next(request)

    key = ratelimit.client_key(
        request.headers.get("x-forwarded-for"),
        request.client.host if request.client else None,
    )
    allowed, retry_after = ratelimit.limiter().check(key)
    if not allowed:
        return JSONResponse(
            {"detail": "Too many requests. The limit is per instance, per minute."},
            status_code=429,
            headers={"Retry-After": str(retry_after)},
        )
    return await call_next(request)


MANIFEST_KEYS = ("dependencies", "devDependencies", "peerDependencies")

# A public endpoint with no ceiling is a liability: every name in a request
# becomes a row in an IN clause and a package to score, so a manifest with
# fifty thousand dependencies would be accepted and run as one enormous query.
# 200 covers any real package.json - the largest in common use are a few
# hundred - and keeps the IN clause well inside SQLite's parameter limit.
MAX_PACKAGES_PER_REQUEST = 200

# The column is String(255); accepting longer would only fail at the insert.
MAX_NAME_LENGTH = 255

# /packages scores every package before it can order them, so the page size
# bounds the response, not the work. See list_packages.
MAX_PAGE = 200


class AnalyseRequest(BaseModel):
    names: list[str] = Field(default_factory=list, max_length=MAX_PACKAGES_PER_REQUEST)
    manifest: dict | None = Field(
        default=None, description="A package.json; dependency names and ranges are read"
    )
    ecosystem: str = Field("npm", max_length=32)

    @model_validator(mode="after")
    def _within_limits(self) -> "AnalyseRequest":
        """Bound the request after the manifest is merged, not just before.

        `names` and `manifest` are each capped on their own by the field
        limits, but a request can carry both, so the total is what matters.
        """
        requested = set(self.names) | set(requirements_from_manifest(self.manifest or {}))
        if len(requested) > MAX_PACKAGES_PER_REQUEST:
            raise ValueError(
                f"{len(requested)} packages requested; the limit is {MAX_PACKAGES_PER_REQUEST}"
            )
        too_long = [n for n in requested if len(n) > MAX_NAME_LENGTH]
        if too_long:
            raise ValueError(
                f"package name longer than {MAX_NAME_LENGTH} characters: {too_long[0][:60]!r}"
            )
        return self


class PackageReport(BaseModel):
    name: str
    ecosystem: str
    latest_version: str | None
    license: str | None
    maintainers: int | None
    deprecated: bool
    last_published_at: datetime | None

    requested_range: str | None
    scored_version: str | None
    resolution: str

    advisories: int
    score: int
    band: str
    reasons: list[str]

    # GitHub enrichment, absent for packages hosted elsewhere or with no
    # declared repository - about 18% of them.
    repo_full_name: str | None = None
    repo_archived: bool | None = None
    repo_pushed_at: datetime | None = None
    repo_contributors: int | None = None
    repo_stars: int | None = None


class AnalyseResponse(BaseModel):
    analysed: list[PackageReport]
    unknown: list[str]
    summary: dict


def requirements_from_manifest(manifest: dict, ecosystem: str = "npm") -> dict[str, str | None]:
    """{name: range} across the dependency sections of a manifest.

    Names are normalised for the ecosystem, because they are about to be used
    as lookup keys against stored rows that were normalised the same way.
    """
    found: dict[str, str | None] = {}
    for key in MANIFEST_KEYS:
        section = manifest.get(key)
        if isinstance(section, dict):
            for name, spec in section.items():
                found[normalise_name(ecosystem, name)] = spec if isinstance(spec, str) else None
    return found


def names_from_manifest(manifest: dict) -> list[str]:
    return sorted(requirements_from_manifest(manifest))


def _row_to_dict(package: Package) -> dict:
    return {
        "name": package.name,
        "ecosystem": package.ecosystem,
        "latest_version": package.latest_version,
        "license": package.license,
        "maintainers": package.maintainers,
        "deprecated": package.deprecated,
        "last_published_at": package.last_published_at,
        "repo_full_name": package.repo_full_name,
        "repo_archived": package.repo_archived,
        "repo_pushed_at": package.repo_pushed_at,
        "repo_contributors": package.repo_contributors,
        "repo_stars": package.repo_stars,
    }


def _resolve(spec: str | None, package: Package) -> tuple[str | None, str]:
    """(version to score against, how we got there)."""
    if not spec:
        return package.latest_version, "latest"
    resolved = ranges.resolve(spec, package.known_versions or [])
    if resolved:
        return resolved, "resolved"
    if ranges.bounds_for(spec) is None:
        return package.latest_version, "unsupported-range"
    # A supported range that matches nothing published - a typo, or a version
    # yanked from the registry.
    return package.latest_version, "no-matching-version"


# Mounted only when a build exists: mounting a missing directory raises at
# import, which would make a missing frontend break the API as well as the page.
if ASSETS.is_dir():
    app.mount("/assets", StaticFiles(directory=ASSETS), name="assets")


@app.get("/", include_in_schema=False)
def index() -> Response:
    """The dashboard, or an explanation of why there isn't one.

    A missing build is a configuration state, not a server fault, so it says
    what to do about it rather than returning a 500 from a missing file.
    """
    if not INDEX.is_file():
        return JSONResponse(
            {
                "detail": (
                    "The dashboard has not been built. Run `npm ci && npm run build` "
                    "in frontend/, or use the Docker image, which does it for you."
                ),
                "api": {
                    "analyse": "POST /analyse",
                    "packages": "GET /packages",
                    "gates": "GET /gates",
                    "health": "GET /healthz",
                    "docs": "GET /docs",
                },
            },
            status_code=503,
        )
    return FileResponse(INDEX)


@app.get("/healthz")
def healthz() -> dict:
    """Liveness plus the freshness numbers worth alerting on."""
    with session_scope() as session:
        packages = session.scalar(select(func.count()).select_from(Package)) or 0
        advisories = session.scalar(select(func.count()).select_from(Advisory)) or 0
        last = session.scalars(select(IngestRun).order_by(IngestRun.id.desc()).limit(1)).first()
        return {
            "status": "ok",
            "packages": packages,
            "advisories": advisories,
            "last_run": (
                {
                    "id": last.id,
                    "source": last.source,
                    "status": last.status,
                    "finished_at": last.finished_at.isoformat() if last.finished_at else None,
                    # A run can finish "partial" for a dozen reasons and
                    # without this there is nowhere to read which one. The
                    # field is already truncated to the first few failures.
                    "error": last.error,
                    "requested": last.requested,
                    "succeeded": last.succeeded,
                    "failed": last.failed,
                }
                if last
                else None
            ),
        }


@app.get("/gates")
def check_gates() -> JSONResponse:
    """Whether the data is fresh and clean enough to be trusted.

    A failing gate answers 503 rather than 200-with-a-flag, so a caller that
    only checks the status code cannot mistake bad data for good. The full
    report is in the body either way - a monitor needs to know which gate
    failed, not just that one did.

    Deliberately separate from /healthz: the platform uses that one to decide
    whether to keep the instance alive, and stale data is not a reason to
    restart a working server.
    """
    report = gates.evaluate()
    return JSONResponse(report, status_code=200 if report["passed"] else 503)


@app.post("/refresh", dependencies=[Depends(require_token)])
async def start_refresh(request: Request) -> JSONResponse:
    """Re-ingest everything the warehouse knows. Returns immediately.

    Ingestion takes a minute or so against two external APIs, which is far
    longer than a caller should hold a connection open for, so this starts the
    work and answers 202. The scheduled workflow polls /gates afterwards to
    find out whether it worked.

    A second request while one is running is declined rather than queued:
    overlapping crawls of the same packages would double the rate-limit
    pressure to produce the same rows twice.
    """
    task = refresh_module.start()
    if task is None:
        return JSONResponse(
            {"status": "already_running", "detail": "A refresh is in flight."},
            status_code=409,
        )
    return JSONResponse({"status": "started"}, status_code=202)


@app.get("/refresh/status", dependencies=[Depends(require_token)])
def refresh_status() -> dict:
    """What the last refresh did, for a caller that wants more than a gate."""
    return {
        "running": refresh_module.state.running,
        "last_summary": refresh_module.state.last_summary,
        "last_error": refresh_module.state.last_error,
    }


@app.post("/analyse", response_model=AnalyseResponse)
def analyse(request: AnalyseRequest) -> AnalyseResponse:
    requirements: dict[str, str | None] = {
        normalise_name(request.ecosystem, name): None for name in request.names
    }
    if request.manifest:
        requirements.update(requirements_from_manifest(request.manifest, request.ecosystem))

    if not requirements:
        return AnalyseResponse(analysed=[], unknown=[], summary={"requested": 0})

    with session_scope() as session:
        packages = session.scalars(
            select(Package).where(
                Package.ecosystem == request.ecosystem,
                Package.name.in_(requirements.keys()),
            )
        ).all()
        known = {p.name: p for p in packages}

        advisories = session.scalars(
            select(Advisory).where(
                Advisory.ecosystem == request.ecosystem,
                Advisory.package_name.in_(known.keys()),
            )
        ).all()

        by_package: dict[str, list[dict]] = {}
        for advisory in advisories:
            by_package.setdefault(advisory.package_name, []).append(
                {
                    "osv_id": advisory.osv_id,
                    "severity": advisory.severity,
                    "fixed_version": advisory.fixed_version,
                    "last_affected": advisory.last_affected,
                }
            )

        reports: list[PackageReport] = []
        for name, package in known.items():
            spec = requirements.get(name)
            scored_version, resolution = _resolve(spec, package)
            found = by_package.get(name, [])
            result = score_package(
                scoring_row(package), found, effective_version=scored_version
            )

            reasons = list(result.reasons)
            if resolution == "unsupported-range":
                reasons.append(
                    f"range {spec!r} is not supported; scored against the latest version"
                )
            elif resolution == "no-matching-version":
                reasons.append(f"no published version satisfies {spec!r}")

            reports.append(
                PackageReport(
                    **_row_to_dict(package),
                    requested_range=spec,
                    scored_version=scored_version,
                    resolution=resolution,
                    advisories=len(found),
                    score=result.score,
                    band=result.band,
                    reasons=reasons,
                )
            )

    reports.sort(key=lambda report: (-report.score, report.name))
    unknown = sorted(set(requirements) - set(known))

    return AnalyseResponse(
        analysed=reports,
        unknown=unknown,
        summary={
            "requested": len(requirements),
            "analysed": len(reports),
            "unknown": len(unknown),
            "high": sum(1 for r in reports if r.band == "high"),
            "medium": sum(1 for r in reports if r.band == "medium"),
            "low": sum(1 for r in reports if r.band == "low"),
            "unresolved_ranges": sum(
                1 for r in reports if r.resolution in {"unsupported-range", "no-matching-version"}
            ),
        },
    )


@app.get("/packages")
def list_packages(
    limit: int = Query(50, ge=1, le=MAX_PAGE),
    ecosystem: str = Query("npm", max_length=32),
) -> dict:
    """Everything known, worst first - the dashboard's backing query.

    This used to score every package in the ecosystem in Python before it could
    order them, because risk is a function and not a column. It is now an
    indexed ORDER BY ... LIMIT against the materialised score, so the work is
    bounded by the page rather than by the warehouse. See scores.py for the
    trade that makes.

    A package with no stored score sorts last and is reported as `unscored`
    rather than as a zero, which would read as "we checked and it is clean".
    """
    with session_scope() as session:
        total = (
            session.scalar(
                select(func.count()).select_from(Package).where(Package.ecosystem == ecosystem)
            )
            or 0
        )

        page = session.scalars(
            select(Package)
            .where(Package.ecosystem == ecosystem)
            .order_by(Package.score.desc().nullslast(), Package.name)
            .limit(limit)
        ).all()

        # One grouped count for the page's packages only - at most MAX_PAGE
        # names, so this stays well inside SQLite's bound-parameter limit.
        counts: dict[str, int] = {}
        if page:
            rows = session.execute(
                select(Advisory.package_name, func.count())
                .where(
                    Advisory.ecosystem == ecosystem,
                    Advisory.package_name.in_([p.name for p in page]),
                )
                .group_by(Advisory.package_name)
            ).all()
            counts = dict(rows)

        packages = [
            {
                **_row_to_dict(package),
                "advisories": counts.get(package.name, 0),
                "score": package.score,
                "band": package.band or "unscored",
                "reasons": package.reasons or [],
                "scored_at": package.scored_at,
            }
            for package in page
        ]

    return {"count": len(packages), "total": total, "packages": packages}
