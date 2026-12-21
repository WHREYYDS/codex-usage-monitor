"""Project previously stored evidence without observing transport."""
import json
GATEWAY_USAGE_ID = """(SELECT min(candidate.id) FROM usage candidate
    WHERE candidate.response_id=w.response_id AND candidate.kind='response'
      AND (json_extract(w.payload,'$.thread_id_hint') IS NULL
           OR candidate.thread_id=json_extract(w.payload,'$.thread_id_hint'))
      AND (json_extract(w.payload,'$.turn_id_hint') IS NULL
           OR candidate.turn_id=json_extract(w.payload,'$.turn_id_hint'))
    HAVING count(*)=1)"""


def apply_to_usage(db,response_id):
    row=db.execute(f"""SELECT w.payload,{GATEWAY_USAGE_ID} AS uid
        FROM response_witnesses w WHERE w.response_id=? AND json_extract(w.payload,'$.source_app') IS NULL""",
        (response_id,)).fetchone()
    if not row:return
    value=json.loads(row['payload'])
    uid=row['uid']
    model=None if value.get('conflict') else value.get('reported_model')
    # A late second account can invalidate a previously unique match.
    db.execute("""UPDATE usage SET observed_model=NULL,model_basis='conflicting_transport_evidence'
        WHERE response_id=? AND kind='response' AND model_basis='transport_response_model'
        AND id IS NOT ?""",(response_id,uid if model else None))
    if uid and model:
        updated=db.execute("""UPDATE usage SET observed_model=?,model_basis='transport_response_model'
            WHERE id=? AND model_basis IS NOT 'response_model'
            AND (observed_model IS NOT ? OR model_basis IS NOT 'transport_response_model')""",(model,uid,model))
        if updated.rowcount:return model
import re
IDENTIFIER=re.compile(r"^[A-Za-z0-9_./:-]{1,240}$")
def prefix_fields(raw,fields,nested=False):
    """Read bounded leading JSON metadata, without searching inside prompt text."""
    text=raw[:65536]
    if isinstance(text,str):text=text.encode('utf-8')[:65536]
    text=text.decode('utf-8',errors='ignore')
    decoder=json.JSONDecoder();position=0;result={}
    def space(at):
        while at<len(text) and text[at].isspace():at+=1
        return at
    position=space(position)
    if position>=len(text) or text[position]!='{':return result
    position+=1
    try:
        while position<len(text):
            position=space(position)
            if text[position]=='}':break
            key,position=decoder.raw_decode(text,position);position=space(position)
            if not isinstance(key,str) or text[position]!=':':break
            position=space(position+1)
            if nested and key=='response':
                result[key]=prefix_fields(text[position:],{'id','model','headers','status','service_tier'})
                # Continue to outer headers only when the nested object fits
                # inside this same bounded prefix; never retain its body.
                position=decoder.raw_decode(text,position)[1]
            else:
                value,position=decoder.raw_decode(text,position)
                if key in fields:result[key]=value
            if fields<=result.keys() and (not nested or 'response' in result):break
            position=space(position)
            if text[position]!=',':break
            position+=1
    except (ValueError,IndexError):pass
    return result

def identifier(value):
    return value if isinstance(value,str) and IDENTIFIER.fullmatch(value) else None
