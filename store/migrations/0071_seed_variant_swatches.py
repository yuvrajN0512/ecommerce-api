"""Carry the colour swatches that were only ever entered by hand.

The storefront shows a colour picker only when a variant has both an
option_two and a color_hex (VariantPicker gates the whole row on it), and
those values reached the development database through the admin, not through
any code. That made them undeployable: a release ships this repository, and
the swatches were not in it — so every deployed catalogue rendered the
products with no colour row at all while the local one looked finished.

Holding them here puts them on the same footing as the rest of the schema.
`migrate` runs on every container start, so a fresh database arrives with the
catalogue already wearing its colours, and nobody has to retype twelve
gradients after a rebuild.

Keyed by SKU rather than product slug: `merge_colour_variants` moves a variant
to a different product and rewrites its option_two, but never its SKU, so
these rows survive that command. Only blank fields are filled, so a swatch
since corrected in the admin is left exactly as staff left it.
"""
from django.db import migrations

# (sku, option_one, option_two, color_hex)
SWATCHES = [
    ('3DE-44448821248065', '1kg', 'Wood',
     '#9c7249'),
    ('3DE-44448815349825', '1kg', 'Silk Gold',
     '#d3af52'),
    ('3DE-44448816037953', '1kg', 'Silk Silver',
     '#c8c8cc'),
    ('3DE-44448733462593', '1kg', 'Black Purple Blue',
     'linear-gradient(135deg,#111111 0% 33%,#7a35b5 33% 67%,#2563c9 67% 100%)'),
    ('3DE-44448731529281', '1kg', 'Black Purple Gold',
     'linear-gradient(135deg,#111111 0% 33%,#7a35b5 33% 67%,#d3af52 67% 100%)'),
    ('3DE-44448740638785', '1kg', 'Black Red Gold',
     'linear-gradient(135deg,#111111 0% 33%,#d42a1e 33% 67%,#d3af52 67% 100%)'),
    ('3DE-44448742080577', '1kg', 'Blue Silver Pink',
     'linear-gradient(135deg,#2563c9 0% 33%,#c8c8cc 33% 67%,#ef6ea8 67% 100%)'),
    ('3DE-44448744177729', '1kg', 'Gold Silver Redcopper',
     'linear-gradient(135deg,#d3af52 0% 33%,#c8c8cc 33% 67%,#b05c2e 67% 100%)'),
    ('3DE-44448739786817', '1kg', 'Green Gold Orange',
     'linear-gradient(135deg,#2e8b37 0% 33%,#d3af52 33% 67%,#ef7d21 67% 100%)'),
    ('3DE-44448742899777', '1kg', 'Orange Blue Green',
     'linear-gradient(135deg,#ef7d21 0% 33%,#2563c9 33% 67%,#2e8b37 67% 100%)'),
    ('3DE-44448740016193', '1kg', 'Purple Orange Blue',
     'linear-gradient(135deg,#7a35b5 0% 33%,#ef7d21 33% 67%,#2563c9 67% 100%)'),
    ('3DE-44448738967617', '1kg', 'Red Blue Green',
     'linear-gradient(135deg,#d42a1e 0% 33%,#2563c9 33% 67%,#2e8b37 67% 100%)'),
    ('3DE-44448739196993', '1kg', 'Red Gold Purple',
     'linear-gradient(135deg,#d42a1e 0% 33%,#d3af52 33% 67%,#7a35b5 67% 100%)'),
    ('3DE-44448739491905', '1kg', 'Red Blue Yellow',
     'linear-gradient(135deg,#d42a1e 0% 33%,#2563c9 33% 67%,#f2c832 67% 100%)'),
    ('3DE-44448805584961', '1kg', 'Black',
     '#111111'),
    ('3DE-44448806436929', '1kg', 'White',
     '#ffffff'),
    ('3DE-44448801685569', '1kg', 'Black',
     '#111111'),
    ('3DE-44448802472001', '1kg', 'Blue',
     '#2563c9'),
    ('3DE-44448803061825', '1kg', 'Green',
     '#2e8b37'),
    ('3DE-44448803455041', '1kg', 'Red',
     '#d42a1e'),
    ('3DE-44448803651649', '1kg', 'Translucent Orange',
     '#f08a3c'),
    ('3DE-44448803815489', '1kg', 'Translucent Yellow',
     '#f2dd6a'),
    ('3DE-44448802209857', '1kg', 'White',
     '#ffffff'),
    ('3DE-44448804700225', '1kg', 'Yellow',
     '#f2c832'),
    ('3DE-44448785956929', '1kg', 'Amber Yellow',
     '#f5b722'),
    ('3DE-44448786579521', '1kg', 'Army Green',
     '#4b5320'),
    ('3DE-44448746340417', '1kg', 'Black',
     '#111111'),
    ('3DE-44448787005505', '1kg', 'Chocolate Brown',
     '#5a3a22'),
    ('3DE-44448787562561', '1kg', 'Creamy Ivory',
     '#f3e8d2'),
    ('3DE-44448787923009', '1kg', 'Cyan',
     '#22b8cf'),
    ('3DE-44448788054081', '1kg', 'Dark Grey',
     '#4a4a4a'),
    ('3DE-44448789004353', '1kg', 'Flamingo',
     '#f4869b'),
    ('3DE-44448789758017', '1kg', 'Fluorescent Green',
     '#6cf24a'),
    ('3DE-44448789987393', '1kg', 'Forest Green',
     '#1f5c37'),
    ('3DE-44448793821249', '1kg', 'Glow In The Dark',
     '#b9f3a0'),
    ('3DE-44448790741057', '1kg', 'Gold',
     '#d3af52'),
    ('3DE-44448790937665', '1kg', 'Lemon Yellow',
     '#f6e04b'),
    ('3DE-44448791167041', '1kg', 'Magenta',
     '#c9257e'),
    ('3DE-44448794476609', '1kg', 'Marble',
     'linear-gradient(135deg,#f4f3f1 0% 45%,#b5b3ae 45% 70%,#efeeec 70%)'),
    ('3DE-44448798736449', '1kg', 'Amber Yellow',
     '#f5b722'),
    ('3DE-44448795099201', '1kg', 'Beige',
     '#e3d6bd'),
    ('3DE-44448796835905', '1kg', 'Black',
     '#111111'),
    ('3DE-44448799162433', '1kg', 'Dark Grey',
     '#4a4a4a'),
    ('3DE-44448799621185', '1kg', 'Navy Blue',
     '#1b2a52'),
    ('3DE-44448801128513', '1kg', 'Red',
     '#d42a1e'),
    ('3DE-44448801423425', '1kg', 'Teal',
     '#128f8b'),
    ('3DE-44448798441537', '1kg', 'White',
     '#ffffff'),
    ('3DE-44448791527489', '1kg', 'Navy Blue',
     '#1b2a52'),
    ('3DE-44448791724097', '1kg', 'Orange',
     '#ef7d21'),
    ('3DE-44448792019009', '1kg', 'Purple',
     '#7a35b5'),
    ('3DE-44448792346689', '1kg', 'Red',
     '#d42a1e'),
    ('3DE-44448792674369', '1kg', 'Royal Blue',
     '#1f43b5'),
    ('3DE-44448792903745', '1kg', 'Skin',
     '#e8c3a0'),
    ('3DE-44448793100353', '1kg', 'Sky Blue',
     '#79c4ef'),
    ('3DE-44448793526337', '1kg', 'Transparent',
     '#dde8ec'),
    ('3DE-44448782778433', '1kg', 'White',
     '#ffffff'),
    ('3DE-44448806633537', '1kg', 'Black',
     '#111111'),
    ('3DE-44448813449281', '1kg', 'Dark Grey',
     '#4a4a4a'),
    ('3DE-44448813154369', '1kg', 'White',
     '#ffffff'),
]


def apply_swatches(apps, schema_editor):
    Variant = apps.get_model("store", "Variant")
    for sku, option_one, option_two, color_hex in SWATCHES:
        variant = Variant.objects.filter(sku=sku).first()
        if variant is None:
            # The catalogue differs between environments; a SKU that is not
            # here yet is not a reason to fail the release.
            continue
        fields = []
        for field, value in (("option_one", option_one), ("option_two", option_two), ("color_hex", color_hex)):
            if value and not getattr(variant, field):
                setattr(variant, field, value)
                fields.append(field)
        if fields:
            variant.save(update_fields=fields)


def clear_swatches(apps, schema_editor):
    """Undo only what this migration set, leaving later edits alone."""
    Variant = apps.get_model("store", "Variant")
    for sku, option_one, option_two, color_hex in SWATCHES:
        variant = Variant.objects.filter(sku=sku).first()
        if variant is None:
            continue
        fields = []
        for field, value in (("option_one", option_one), ("option_two", option_two), ("color_hex", color_hex)):
            if getattr(variant, field) == value:
                setattr(variant, field, "")
                fields.append(field)
        if fields:
            variant.save(update_fields=fields)


class Migration(migrations.Migration):
    dependencies = [("store", "0070_nest_filament_brands_and_resin_ranges")]
    operations = [migrations.RunPython(apply_swatches, clear_swatches)]
