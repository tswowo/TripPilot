ALTER TABLE trippilot_guides
    DROP CONSTRAINT IF EXISTS trippilot_guides_category_check;

ALTER TABLE trippilot_guides
    ADD CONSTRAINT trippilot_guides_category_check
    CHECK (category IN ('景区规则', '美食避坑', '动线指南', '其他'));
