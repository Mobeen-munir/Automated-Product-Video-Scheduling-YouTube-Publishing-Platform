"""Product and multi-angle product image management routes."""

import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.database import get_db
from app.dependencies import get_current_user
from app.models import Product, ProductImage, User, Video
from app.rate_limit import rate_limit
from app.schemas import ProductCreate, ProductImageOut, ProductOut, ProductUpdate
from app.services.storage import get_storage_backend
from app.services.validation import validate_image_bytes

router = APIRouter(prefix="/api/products", tags=["products"])


def _image_to_out(img: ProductImage) -> ProductImageOut:
    storage = get_storage_backend(img.storage_backend)
    return ProductImageOut(
        id=img.id,
        product_id=img.product_id,
        angle_label=img.angle_label,
        original_filename=img.original_filename,
        mime_type=img.mime_type,
        file_size_bytes=img.file_size_bytes,
        sort_order=img.sort_order,
        preview_url=storage.generate_signed_url(img.storage_key),
        created_at=img.created_at,
    )


def _product_to_out(product: Product, video_count: int) -> ProductOut:
    return ProductOut(
        id=product.id,
        name=product.name,
        sku=product.sku,
        category=product.category,
        price=product.price,
        product_url=product.product_url,
        description=product.description,
        images=[_image_to_out(img) for img in product.images],
        video_count=video_count,
        created_at=product.created_at,
        updated_at=product.updated_at,
    )


def _get_owned_product(db: Session, product_id: str, user_id: str) -> Product:
    product = db.scalar(
        select(Product)
        .options(selectinload(Product.images))
        .where(Product.id == product_id, Product.user_id == user_id)
        .execution_options(populate_existing=True)
    )
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found.")
    return product


@router.get("", response_model=list[ProductOut])
def list_products(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    products = db.scalars(
        select(Product)
        .options(selectinload(Product.images))
        .where(Product.user_id == current_user.id)
        .order_by(Product.created_at.desc())
    ).all()

    counts_rows = db.execute(
        select(Video.product_id, func.count(Video.id))
        .where(Video.user_id == current_user.id)
        .group_by(Video.product_id)
    ).all()
    counts = {pid: cnt for pid, cnt in counts_rows}

    return [_product_to_out(p, counts.get(p.id, 0)) for p in products]


@router.post("", response_model=ProductOut, status_code=status.HTTP_201_CREATED)
def create_product(
    payload: ProductCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    product = Product(
        user_id=current_user.id,
        name=payload.name,
        sku=payload.sku.strip() if payload.sku else None,
        category=payload.category.strip() if payload.category else None,
        price=payload.price.strip() if payload.price else None,
        product_url=payload.product_url.strip() if payload.product_url else None,
        description=payload.description.strip(),
    )
    db.add(product)
    db.commit()
    db.refresh(product)
    return _product_to_out(product, 0)


@router.get("/{product_id}", response_model=ProductOut)
def get_product(
    product_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    product = _get_owned_product(db, product_id, current_user.id)
    vid_count = db.scalar(
        select(func.count(Video.id)).where(
            Video.product_id == product.id, Video.user_id == current_user.id
        )
    ) or 0
    return _product_to_out(product, vid_count)


@router.patch("/{product_id}", response_model=ProductOut)
def update_product(
    product_id: str,
    payload: ProductUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    product = _get_owned_product(db, product_id, current_user.id)
    data = payload.model_dump(exclude_unset=True)
    for field, val in data.items():
        if isinstance(val, str):
            val = val.strip()
        setattr(product, field, val)
    db.commit()
    db.refresh(product)
    vid_count = db.scalar(
        select(func.count(Video.id)).where(
            Video.product_id == product.id, Video.user_id == current_user.id
        )
    ) or 0
    return _product_to_out(product, vid_count)


@router.delete("/{product_id}")
def delete_product(
    product_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    product = _get_owned_product(db, product_id, current_user.id)
    videos = db.scalars(
        select(Video).where(Video.product_id == product.id, Video.user_id == current_user.id)
    ).all()
    if any(v.status == "publishing" for v in videos):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot delete a product while one of its videos is actively publishing.",
        )

    for img in product.images:
        try:
            get_storage_backend(img.storage_backend).delete(img.storage_key)
        except Exception:
            pass

    for vid in videos:
        try:
            get_storage_backend(vid.storage_backend).delete(vid.storage_key)
        except Exception:
            pass

    db.delete(product)
    db.commit()
    return {"ok": True}


@router.post(
    "/{product_id}/images",
    response_model=list[ProductImageOut],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit("upload_images", limit=30, window_seconds=300))],
)
async def upload_product_images(
    product_id: str,
    files: list[UploadFile] = File(...),
    angle_labels: list[str] | None = Form(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    settings = get_settings()
    product = _get_owned_product(db, product_id, current_user.id)

    if len(product.images) + len(files) > settings.max_images_per_product:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"A product can have at most {settings.max_images_per_product} angle images.",
        )

    storage = get_storage_backend()
    created: list[ProductImage] = []
    start_order = len(product.images)

    for idx, upload in enumerate(files):
        data, filename, mime = await validate_image_bytes(upload)
        ext = Path(filename).suffix.lower() or ".jpg"
        key = f"users/{current_user.id}/products/{product.id}/images/{uuid.uuid4().hex}{ext}"
        storage.put_bytes(key, data, mime)

        label = "Angle"
        if angle_labels and idx < len(angle_labels) and angle_labels[idx].strip():
            label = angle_labels[idx].strip()[:80]

        img = ProductImage(
            product_id=product.id,
            user_id=current_user.id,
            angle_label=label,
            original_filename=filename,
            storage_key=key,
            storage_backend=storage.backend_name,
            mime_type=mime,
            file_size_bytes=len(data),
            sort_order=start_order + idx,
        )
        db.add(img)
        created.append(img)

    db.commit()
    for img in created:
        db.refresh(img)
    return [_image_to_out(img) for img in created]


@router.delete("/{product_id}/images/{image_id}")
def delete_product_image(
    product_id: str,
    image_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    img = db.scalar(
        select(ProductImage).where(
            ProductImage.id == image_id,
            ProductImage.product_id == product_id,
            ProductImage.user_id == current_user.id,
        )
    )
    if not img:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product image not found.")

    try:
        get_storage_backend(img.storage_backend).delete(img.storage_key)
    except Exception:
        pass
    db.delete(img)
    db.commit()
    return {"ok": True}
