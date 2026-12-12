"""PCP requirements CLI for one explicitly configured Chat Completions endpoint."""
import argparse
import json
from pathlib import Path
import sys

from .chat_producer import ChatError, ChatProducer, strict_object
from .order import fingerprint, work_order
from .service import assess


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse can echo user-supplied argument values.
        self.exit(2, '{"ready":false,"error":"invalid_arguments"}\n')


def main(argv=None):
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--order-id", required=True)
    parser.add_argument("--goal-file", type=Path, required=True)
    parser.add_argument("--supplement", action="append", default=[], metavar="ID=TEXT")
    parser.add_argument("--review", type=Path, help="Trusted local review, never sent")
    parser.add_argument("--endpoint", required=True, help="Full HTTPS Chat Completions URL")
    parser.add_argument("--model", required=True)
    parser.add_argument("--key-env", required=True, help="Environment variable name only")
    parser.add_argument("--timeout", type=float, default=60, help="Socket timeout in seconds")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    info = {"ready": False}
    producer = None
    try:
        if args.out.exists() or args.out.is_symlink() or not args.out.parent.is_dir():
            raise ChatError("output_unavailable")
        supplements = [item.split("=", 1) for item in args.supplement]
        order = work_order(args.order_id, args.goal_file.read_bytes().decode("utf-8"), supplements)
        info.update(order_id=order["order_id"], source_sha256=order["source_sha256"])
        review = None
        if args.review:
            review = strict_object(args.review.read_text(encoding="utf-8"), "invalid_review_json")
            info["review_sha256"] = fingerprint(review)
        producer = ChatProducer(args.endpoint, args.model, args.key_env, args.timeout)
        report = assess(order, producer, review)
        with args.out.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
        validation = report["validation"]
        info.update(producer.info, ready=report["handoff"]["ready"],
                    structure=validation["structure"]["passed"],
                    semantic=validation["semantic"]["status"],
                    structure_findings=len(validation["structure"]["findings"]),
                    semantic_findings=len(validation["semantic"]["findings"]),
                    issues=len(report["issues"]))
        print(json.dumps(info))
        if not info["structure"] or info["semantic"] == "invalid_review":
            return 2
        return 0 if info["ready"] else 1
    except (ChatError, OSError, ValueError, RecursionError) as exc:
        if producer:
            info.update(producer.info)
        info["error"] = str(exc) if isinstance(exc, ChatError) else "local_input_or_output"
        print(json.dumps(info), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
