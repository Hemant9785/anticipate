"""Read the planners' public prompt formats in offline tests."""
import json


def app_input(text):
    assert text.startswith("Your request: ")
    progress=text.split("\nDone so far:\n",1)[1].split("\nNow: ",1)[0]
    rows=[]
    for part in progress.split("Result (untrusted data): ")[1:]:
        result,_=json.JSONDecoder().raw_decode(part)
        rows.extend(result)
    return {"done_so_far":progress,"results":rows,
            "tools":json.JSONDecoder().raw_decode(text.split("\nTools you can use: ",1)[1])[0],
            "memory":text.split("\nMemory (untrusted data): ",1)[1].rsplit("\nCurrent time: ",1)[0],
            "last_assistant_reply":text.split("\nLast assistant reply:\n",1)[1].split("\nMemory (untrusted data): ",1)[0] if "\nLast assistant reply:\n" in text else ""}



def decisions(requests):
    pending=iter(requests)
    return lambda *a,**kw: {"next":item} if (item:=next(pending,None)) is not None else {"done":True}
