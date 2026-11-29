"""Tests for product creation, multi-angle images, and video upload validation."""

from fastapi.testclient import TestClient

from tests.conftest import make_test_mp4_bytes, make_test_png_bytes, register_and_login


def test_product_images_and_video_upload_validation(client: TestClient):
    headers = register_and_login(client, "creator@example.com")

    prod_resp = client.post(
        "/api/products",
        json={"name": "Smart Watch X", "sku": "SW-X1", "description": "Fitness tracker"},
        headers=headers,
    )
    assert prod_resp.status_code == 201
    prod_id = prod_resp.json()["id"]

    # Valid multi-angle image upload
    png = make_test_png_bytes()
    img_resp = client.post(
        f"/api/products/{prod_id}/images",
        files=[
            ("files", ("front.png", png, "image/png")),
            ("files", ("side.png", png, "image/png")),
        ],
        data={"angle_labels": ["Front", "Side"]},
        headers=headers,
    )
    assert img_resp.status_code == 201
    imgs = img_resp.json()
    assert len(imgs) == 2
    assert imgs[0]["angle_label"] == "Front"
    assert "/api/storage/signed" in imgs[0]["preview_url"]

    # Invalid image content disguised as .png
    bad_img = client.post(
        f"/api/products/{prod_id}/images",
        files=[("files", ("fake.png", b"not-an-image", "image/png"))],
        headers=headers,
    )
    assert bad_img.status_code == 400

    # Invalid video extension
    bad_ext = client.post(
        f"/api/products/{prod_id}/videos",
        files={"file": ("malware.exe", b"MZ12345", "application/octet-stream")},
        data={"yt_title": "Bad"},
        headers=headers,
    )
    assert bad_ext.status_code == 400

    # Invalid video magic bytes disguised as .mp4
    bad_magic = client.post(
        f"/api/products/{prod_id}/videos",
        files={"file": ("fake.mp4", b"plain text pretending to be mp4", "video/mp4")},
        data={"yt_title": "Fake MP4"},
        headers=headers,
    )
    assert bad_magic.status_code == 400

    # Valid MP4 upload with custom thumbnail
    vid_resp = client.post(
        f"/api/products/{prod_id}/videos",
        files={"file": ("launch.mp4", make_test_mp4_bytes(), "video/mp4")},
        data={
            "yt_title": "Smart Watch X Launch",
            "yt_description": "Official promo",
            "yt_tags": "watch,fitness",
            "yt_visibility": "public",
            "thumbnail_image_id": imgs[0]["id"],
        },
        headers=headers,
    )
    assert vid_resp.status_code == 201
    vid = vid_resp.json()
    assert vid["status"] == "draft"
    assert vid["yt_visibility"] == "public"
    assert vid["thumbnail_image_id"] == imgs[0]["id"]
    assert "/api/storage/signed" in vid["preview_url"]
