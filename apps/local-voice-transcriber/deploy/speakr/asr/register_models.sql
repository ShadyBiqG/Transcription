-- Preserve all existing user/admin model choices and the default model.
UPDATE system_setting
SET value = (
    SELECT jsonb_agg(
        CASE WHEN item->>'value' = 'gigaam-v3-e2e-ctc'
        THEN jsonb_set(item, '{label}', to_jsonb('GigaAM v3 + pyannote'::text))
        ELSE item END ORDER BY ordinal
    )::text
    FROM jsonb_array_elements(value::jsonb) WITH ORDINALITY AS models(item, ordinal)
)
WHERE key = 'transcription_models_visible_json';

UPDATE system_setting
SET value = (value::jsonb || jsonb_build_array(jsonb_build_object(
    'value', 'gigaam-v3-e2e-ctc-nemotron',
    'label', 'GigaAM v3 + Nemotron (число спикеров авто)'
)))::text
WHERE key = 'transcription_models_visible_json'
  AND NOT value::jsonb @> '[{"value":"gigaam-v3-e2e-ctc-nemotron"}]'::jsonb;

UPDATE system_setting
SET value = (value::jsonb || jsonb_build_array(jsonb_build_object(
    'value', 'gigaam-v4-rnnt',
    'label', 'GigaAM v4 RNN-T + pyannote'
)))::text
WHERE key = 'transcription_models_visible_json'
  AND NOT value::jsonb @> '[{"value":"gigaam-v4-rnnt"}]'::jsonb;

UPDATE system_setting
SET value = (value::jsonb || jsonb_build_array(jsonb_build_object(
    'value', 'gigaam-v4-rnnt-nemotron',
    'label', 'GigaAM v4 RNN-T + Nemotron (число спикеров авто)'
)))::text
WHERE key = 'transcription_models_visible_json'
  AND NOT value::jsonb @> '[{"value":"gigaam-v4-rnnt-nemotron"}]'::jsonb;
