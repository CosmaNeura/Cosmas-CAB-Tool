-- Same canonical output as 019, linear in document length. Callers digest whole
-- notes while holding the encounter lock, so per-character text concatenation
-- and positional substr() are not allowed here. Owner, ACL and callers are kept.
BEGIN;
CREATE OR REPLACE FUNCTION public.cosmaneura_handoff_canonical(value jsonb) RETURNS text
LANGUAGE plpgsql IMMUTABLE STRICT SET search_path=pg_catalog,public AS $$
DECLARE result text;
BEGIN
 CASE jsonb_typeof(value)
 WHEN 'object' THEN
   SELECT '{'||COALESCE(string_agg(public.cosmaneura_handoff_canonical(to_jsonb(key))||':'||
     public.cosmaneura_handoff_canonical(val),',' ORDER BY key COLLATE "C"),'')||'}' INTO result
     FROM jsonb_each(value) AS items(key,val);
 WHEN 'array' THEN
   SELECT '['||COALESCE(string_agg(public.cosmaneura_handoff_canonical(val),',' ORDER BY n),'')||']' INTO result
     FROM jsonb_array_elements(value) WITH ORDINALITY AS items(val,n);
 WHEN 'string' THEN
   -- jsonb text already escapes quotes, backslashes and controls; only code
   -- points >= 127 need ASCII \u escapes (UTF-16 surrogate pairs above BMP).
   result:=value::text;
   IF result ~ '[^ -~]' THEN
     SELECT string_agg(CASE WHEN cp<127 THEN token
       WHEN cp<=65535 THEN chr(92)||'u'||lpad(to_hex(cp),4,'0')
       ELSE chr(92)||'u'||to_hex(55296+(cp-65536)/1024)||chr(92)||'u'||to_hex(56320+(cp-65536)%1024) END,
       '' ORDER BY n) INTO result
     FROM regexp_matches(result,'[ -~]+|[^ -~]','g') WITH ORDINALITY AS items(m,n),
       LATERAL (SELECT m[1] AS token,ascii(m[1]) AS cp) AS t;
   END IF;
 ELSE result:=value::text;
 END CASE;
 RETURN result;
END $$;
REVOKE ALL ON FUNCTION public.cosmaneura_handoff_canonical(jsonb) FROM PUBLIC;
COMMIT;
