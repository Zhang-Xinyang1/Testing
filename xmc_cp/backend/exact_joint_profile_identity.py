"""Identify a single member of a complete replayed CP recipe-type cover."""

from hashlib import sha256
import json


def joint_profile_identity(cover, row):
    fields = dict(inputSha256=cover['inputSha256'], threshold=cover['through'],
                  typeOrder=cover['typeOrder'], recipeOrder=cover['jointRecipeOrder'], typeMasks=list(row))
    serialized = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return dict(fields, profileSha256=sha256(serialized).hexdigest())


def require_joint_profile(cover, record):
    """Reject a profile not present in the current complete replay, even with a valid hash."""
    if cover.get('jointStatus') != 'COMPLETE' or not isinstance(record, dict):
        raise ValueError('A joint profile requires a complete recipe-type cover replay')
    masks = record.get('typeMasks')
    if (not isinstance(masks, list) or not all(type(mask) is int for mask in masks)
            or masks not in cover['jointTypeMasks'] or joint_profile_identity(cover, masks) != record):
        raise ValueError('The joint profile does not match the current complete recipe-type cover replay')
    return masks
