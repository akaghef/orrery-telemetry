"""Submit one invitation to an existing local Herdr AI workspace."""
import argparse
import os
import subprocess


def invitation(role, topic, players, rematch):
    a, b, c = players
    player = dict(A=a, B=b, C=c)[role]
    intro = f"Herdr 上の ORRERY Mail でしりとり。共通 topic は {topic}。あなたは {player} です。"
    if rematch:
        rules = (
            "参加確認済みの3人で前局と同じルール・順番でもう5手。"
            "ひらがなの一般名詞で、重複と「ん」・長音符・小書き仮名で終わる語は禁止。"
            "手番の本文は語列だけ。5手目の人から完成列が届いたら、その人に受領を返して終了です。"
        )
    else:
        rules = (
            f"参加確認済みの3人で5手。{a} → {b} → {c} → {a} → {b}。\n"
            "この局で直前の人から届いた語列に続けます。初手は自由です。"
            "直前の語の最後のかなで始まる、未使用のひらがなの一般名詞を一語加えます。"
            "「ん」・長音符・小書き仮名で終わる語は禁止。\n"
            "全員がルールと順番を知っています。1〜4手目は次の1人だけに「→」でつないだ語列だけを送ります。"
            "5手目は完成列をほかの2人に送り、2人が5手目の人に受領を返して終了です。"
        )
    return "\n".join((intro, rules, "手番が来たら、語列を確認して一語加え、すぐに送ってください。初手も一語決めたらすぐに送ってください。"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("A", "B", "C"))
    parser.add_argument("topic")
    parser.add_argument("--rematch", action="store_true")
    args = parser.parse_args()
    if args.rematch and args.role != "A":
        parser.error("Only A receives a rematch invitation.")
    players = [os.environ["MAIL_" + r] for r in "ABC"]
    prompt = invitation(args.role, args.topic, players, args.rematch)
    result = subprocess.run(["herdr", "agent", "prompt", os.environ["AI_PANE"], prompt])
    raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
