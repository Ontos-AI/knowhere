from loguru import logger


def process_llm_history(
    paras, his_k=10
):  # under development, if we need to parse the history
    his_record = ""
    try:
        logger.debug(
            f"process_llm_history start: paras keys={list(paras.keys()) if paras else 'None'}"
        )
        histories = paras.get("histories", [])
        try:
            use_his = paras.get("use_his", False)
        except Exception:
            use_his = False

        if len(histories) >= 1 and use_his:
            his_infos = histories[-his_k:]
            for i, his in enumerate(his_infos):
                his_record += (
                    f"Previous question {i + 1}: {his[0]}    "
                    f"Previous answer {i + 1}: {his[1]}\n"
                )
            his_record = his_record.strip()
    except Exception:
        pass
    return his_record
