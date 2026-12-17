-- Keep historical bindings, including labels that normalize to the same name.
CREATE INDEX sites_label_name ON sites(rtrim(replace(label,'-',''),'0123456789'));
CREATE INDEX sites_slug_name ON sites(rtrim(replace(slug,'-',''),'0123456789'));
