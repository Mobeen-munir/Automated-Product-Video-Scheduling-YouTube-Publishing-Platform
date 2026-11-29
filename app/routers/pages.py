"""Server-rendered HTML page routes with authentication protection."""

from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.database import get_db
from app.dependencies import get_optional_session
from app.models import Product, PublishJob, User, UserSession, Video, YouTubeChannel
from app.routers.products import _product_to_out
from app.routers.videos import _video_to_out
from app.routers.youtube import _to_channel_out

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter(tags=["pages"])


def _base_context(request: Request, user: User | None, csrf_token: str | None) -> dict[str, object]:
    settings = get_settings()
    return {
        "request": request,
        "user": user,
        "csrf_token": csrf_token or "",
        "app_name": settings.app_name,
        "storage_mode": settings.effective_storage_mode,
        "google_oauth_configured": settings.google_oauth_configured,
        "demo_mode": settings.demo_mode,
        "max_video_size_mb": settings.max_video_size_mb,
        "max_image_size_mb": settings.max_image_size_mb,
        "google_redirect_uri": settings.google_redirect_uri,
    }


def _login_redirect(request: Request) -> RedirectResponse:
    next_path = request.url.path
    if request.url.query:
        next_path = f"{next_path}?{request.url.query}"
    return RedirectResponse(
        url=f"/login?{urlencode({'next': next_path})}",
        status_code=status.HTTP_302_FOUND,
    )


@router.get("/", response_class=HTMLResponse)
def home_page(
    auth_ctx: tuple[User, UserSession] | None = Depends(get_optional_session),
):
    if auth_ctx:
        return RedirectResponse(url="/dashboard", status_code=status.HTTP_302_FOUND)
    return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)


@router.get("/login", response_class=HTMLResponse)
def login_page(
    request: Request,
    next: str = Query(default="/dashboard"),
    oauth_error: str | None = Query(default=None),
    auth_ctx: tuple[User, UserSession] | None = Depends(get_optional_session),
):
    if auth_ctx:
        return RedirectResponse(url="/dashboard", status_code=status.HTTP_302_FOUND)
    ctx = _base_context(request, None, None)
    ctx.update({"mode": "login", "next_url": next, "oauth_error": oauth_error})
    return templates.TemplateResponse(request, "auth.html", ctx)


@router.get("/register", response_class=HTMLResponse)
def register_page(
    request: Request,
    next: str = Query(default="/dashboard"),
    auth_ctx: tuple[User, UserSession] | None = Depends(get_optional_session),
):
    if auth_ctx:
        return RedirectResponse(url="/dashboard", status_code=status.HTTP_302_FOUND)
    ctx = _base_context(request, None, None)
    ctx.update({"mode": "register", "next_url": next, "oauth_error": None})
    return templates.TemplateResponse(request, "auth.html", ctx)


@router.get("/dashboard", response_class=HTMLResponse)
def dashboard_page(
    request: Request,
    status_filter: str = Query(default="all", alias="status"),
    auth_ctx: tuple[User, UserSession] | None = Depends(get_optional_session),
    db: Session = Depends(get_db),
):
    if not auth_ctx:
        return _login_redirect(request)
    user, sess = auth_ctx

    all_videos = db.scalars(
        select(Video)
        .options(
            selectinload(Video.product),
            selectinload(Video.youtube_channel),
            selectinload(Video.publish_jobs).selectinload(PublishJob.attempt_logs),
        )
        .where(Video.user_id == user.id)
        .order_by(Video.created_at.desc())
    ).all()

    counts = {
        "all": len(all_videos),
        "draft": sum(1 for v in all_videos if v.status == "draft"),
        "scheduled": sum(1 for v in all_videos if v.status == "scheduled"),
        "publishing": sum(1 for v in all_videos if v.status == "publishing"),
        "published": sum(1 for v in all_videos if v.status == "published"),
        "failed": sum(1 for v in all_videos if v.status == "failed"),
    }

    filtered = [
        _video_to_out(v)
        for v in all_videos
        if status_filter == "all" or v.status == status_filter
    ]

    channels = db.scalars(
        select(YouTubeChannel)
        .where(YouTubeChannel.user_id == user.id)
        .order_by(YouTubeChannel.created_at.desc())
    ).all()

    products_count = db.scalar(
        select(func.count(Product.id)).where(Product.user_id == user.id)
    ) or 0

    ctx = _base_context(request, user, sess.csrf_token)
    ctx.update(
        {
            "active_nav": "dashboard",
            "videos": filtered,
            "counts": counts,
            "status_filter": status_filter,
            "channels": [_to_channel_out(c) for c in channels],
            "products_count": products_count,
        }
    )
    return templates.TemplateResponse(request, "dashboard.html", ctx)


@router.get("/products", response_class=HTMLResponse)
def products_page(
    request: Request,
    auth_ctx: tuple[User, UserSession] | None = Depends(get_optional_session),
    db: Session = Depends(get_db),
):
    if not auth_ctx:
        return _login_redirect(request)
    user, sess = auth_ctx

    products = db.scalars(
        select(Product)
        .options(selectinload(Product.images))
        .where(Product.user_id == user.id)
        .order_by(Product.created_at.desc())
    ).all()
    counts_rows = db.execute(
        select(Video.product_id, func.count(Video.id))
        .where(Video.user_id == user.id)
        .group_by(Video.product_id)
    ).all()
    counts = {pid: cnt for pid, cnt in counts_rows}

    ctx = _base_context(request, user, sess.csrf_token)
    ctx.update(
        {
            "active_nav": "products",
            "products": [_product_to_out(p, counts.get(p.id, 0)) for p in products],
        }
    )
    return templates.TemplateResponse(request, "products.html", ctx)


@router.get("/products/{product_id}", response_class=HTMLResponse)
def product_detail_page(
    product_id: str,
    request: Request,
    auth_ctx: tuple[User, UserSession] | None = Depends(get_optional_session),
    db: Session = Depends(get_db),
):
    if not auth_ctx:
        return _login_redirect(request)
    user, sess = auth_ctx

    product = db.scalar(
        select(Product)
        .options(selectinload(Product.images))
        .where(Product.id == product_id, Product.user_id == user.id)
    )
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found.")

    videos = db.scalars(
        select(Video)
        .options(
            selectinload(Video.product),
            selectinload(Video.youtube_channel),
            selectinload(Video.publish_jobs).selectinload(PublishJob.attempt_logs),
        )
        .where(Video.product_id == product.id, Video.user_id == user.id)
        .order_by(Video.created_at.desc())
    ).all()

    channels = db.scalars(
        select(YouTubeChannel)
        .where(YouTubeChannel.user_id == user.id)
        .order_by(YouTubeChannel.created_at.desc())
    ).all()

    ctx = _base_context(request, user, sess.csrf_token)
    ctx.update(
        {
            "active_nav": "products",
            "product": _product_to_out(product, len(videos)),
            "videos": [_video_to_out(v) for v in videos],
            "channels": [_to_channel_out(c) for c in channels],
        }
    )
    return templates.TemplateResponse(request, "product_detail.html", ctx)


@router.get("/videos/{video_id}", response_class=HTMLResponse)
def video_detail_page(
    video_id: str,
    request: Request,
    auth_ctx: tuple[User, UserSession] | None = Depends(get_optional_session),
    db: Session = Depends(get_db),
):
    if not auth_ctx:
        return _login_redirect(request)
    user, sess = auth_ctx

    video = db.scalar(
        select(Video)
        .options(
            selectinload(Video.product).selectinload(Product.images),
            selectinload(Video.youtube_channel),
            selectinload(Video.publish_jobs).selectinload(PublishJob.attempt_logs),
        )
        .where(Video.id == video_id, Video.user_id == user.id)
    )
    if not video:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video not found.")

    channels = db.scalars(
        select(YouTubeChannel)
        .where(YouTubeChannel.user_id == user.id)
        .order_by(YouTubeChannel.created_at.desc())
    ).all()

    ctx = _base_context(request, user, sess.csrf_token)
    ctx.update(
        {
            "active_nav": "dashboard",
            "video": _video_to_out(video),
            "product": _product_to_out(video.product, 0) if video.product else None,
            "channels": [_to_channel_out(c) for c in channels],
        }
    )
    return templates.TemplateResponse(request, "video_detail.html", ctx)


@router.get("/channels", response_class=HTMLResponse)
def channels_page(
    request: Request,
    connected: str | None = Query(default=None),
    oauth_error: str | None = Query(default=None),
    auth_ctx: tuple[User, UserSession] | None = Depends(get_optional_session),
    db: Session = Depends(get_db),
):
    if not auth_ctx:
        return _login_redirect(request)
    user, sess = auth_ctx

    channels = db.scalars(
        select(YouTubeChannel)
        .where(YouTubeChannel.user_id == user.id)
        .order_by(YouTubeChannel.created_at.desc())
    ).all()

    ctx = _base_context(request, user, sess.csrf_token)
    ctx.update(
        {
            "active_nav": "channels",
            "channels": [_to_channel_out(c) for c in channels],
            "connected_notice": connected,
            "oauth_error": oauth_error,
        }
    )
    return templates.TemplateResponse(request, "channels.html", ctx)
