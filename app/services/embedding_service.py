"""
Embedding generation service.

All functions produce a 512-dimensional normalized float vector
from a product image. Torch is imported lazily for light Lambda cold starts.
"""

import io

from PIL import Image

from app.models.clip_model import get_model


def generate_embedding_from_path(image_path: str) -> list[float]:
    """Load image from disk and return CLIP embedding."""
    image = Image.open(image_path).convert("RGB")
    return generate_embedding_from_image(image)


def generate_embedding_from_bytes(image_bytes: bytes) -> list[float]:
    """Accept raw bytes (camera upload) and return CLIP embedding."""
    image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    return generate_embedding_from_image(image)


def generate_embedding_from_image(image: Image.Image) -> list[float]:
    """
    Core function: preprocess image → CLIP encode → L2 normalize → return vector.

    Returns a 512-dimensional float list (for ViT-B/32).
    """
    return generate_embeddings_from_images([image])[0]


def generate_embeddings_from_images(images: list[Image.Image]) -> list[list[float]]:
    """
    Batch function: preprocess multiple images → stack into single batch tensor
    → single CLIP encode_image forward pass → L2 normalize → return list of 512-d vectors.
    """
    if not images:
        return []
    import torch

    model, preprocess, _ = get_model()
    device = next(model.parameters()).device

    tensors = torch.stack([preprocess(img) for img in images]).to(device)

    with torch.no_grad():
        features = model.encode_image(tensors)
        features = features / features.norm(dim=-1, keepdim=True)

    return features.cpu().numpy().tolist()
