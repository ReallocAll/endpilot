"""Project legacy and modern crafting catalogs into their shared fields."""

_LEGACY_FIELDS = {
    "SHAPELESS_RECIPE": ("shapeless_recipes", "shapeless_recipe"),
    "USER_DATA_SHAPELESS_RECIPE": ("user_data_shapeless_recipes", "shapeless_recipe"),
    "SHAPED_RECIPE": ("shaped_recipes", "shaped_recipe"),
    "SHAPELESS_CHEMISTRY_RECIPE": ("shapeless_chemistry_recipes", "shapeless_chemistry_recipe"),
    "SHAPED_CHEMISTRY_RECIPE": ("shaped_chemistry_recipes", "shaped_chemistry_recipe"),
    "SMITHING_TRANSFORM_RECIPE": ("smithing_transform_recipes", "smithing_transform_recipe"),
    "SMITHING_TRIM_RECIPE": ("smithing_trim_recipes", "smithing_trim_recipe"),
}


def recipe_entries(packet, kinds):
    legacy = getattr(packet, "crafting_entries", None)
    if legacy is None:
        for kind in kinds:
            for entry in getattr(packet, kind, ()) or ():
                yield kind, entry
    else:
        for wrapper in legacy:
            mapping = _LEGACY_FIELDS.get(wrapper.entry_type.name)
            if mapping is not None:
                yield mapping[0], getattr(wrapper, mapping[1])


def ingredient_fields(ingredient, item_names):
    if not hasattr(ingredient, "descriptor"):
        return item_names.get(int(ingredient.id)), None, int(ingredient.aux_value)
    descriptor = ingredient.descriptor or {}
    if isinstance(descriptor, dict):
        aux = (getattr(ingredient, "aux_value", None)
               if descriptor.keys() in ({"name"}, {"item_tag"}) else None)
        return descriptor.get("name"), descriptor.get("item_tag"), aux
    kind = descriptor.internal_type.name
    name = (item_names.get(int(descriptor.id)) if kind == "DEFAULT"
            else descriptor.name if kind == "DEFERRED" else None)
    # Older tag descriptors carry only a tag name, with no aux restriction.
    if kind == "ITEM_TAG":
        return None, descriptor.name, 32767
    return name, None, int(descriptor.aux_value) if kind in ("DEFAULT", "DEFERRED") else None
