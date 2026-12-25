import argparse
import json
from src.injector.faults import FaultInjector


def main() -> None:
    parser = argparse.ArgumentParser(description="Aegis5G Fault-Injection CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_link = sub.add_parser("link", help="Inject tc/netem impairment")
    p_link.add_argument("--target", default="link-n3", choices=["link-n3", "link-egress"])
    p_link.add_argument("--delay", type=int, default=180)
    p_link.add_argument("--jitter", type=int, default=20)
    p_link.add_argument("--loss", type=float, default=15.0)
    p_link.add_argument("--run-id", default=None)

    p_crash = sub.add_parser("crash", help="Kill a UPF container")
    p_crash.add_argument("--target", default="upf-1", choices=["upf-1", "upf-2"])
    p_crash.add_argument("--run-id", default=None)

    p_stall = sub.add_parser("stall", help="Pause or CPU-throttle AMF/SMF")
    p_stall.add_argument("--target", default="amf", choices=["amf", "smf"])
    p_stall.add_argument("--mode", default="pause", choices=["pause", "throttle"])
    p_stall.add_argument("--cpus", type=float, default=0.05)
    p_stall.add_argument("--run-id", default=None)

    p_reset = sub.add_parser("reset", help="Clear all faults and restore healthy baseline")
    p_reset.add_argument("--no-ue-restore", action="store_true")

    args = parser.parse_args()
    inj = FaultInjector()

    if args.cmd == "link":
        res = inj.inject_link_impairment(
            link=args.target, delay_ms=args.delay, jitter_ms=args.jitter,
            loss_pct=args.loss, run_id=args.run_id,
        )
    elif args.cmd == "crash":
        res = inj.inject_upf_crash(target=args.target, run_id=args.run_id)
    elif args.cmd == "stall":
        res = inj.inject_nf_stall(
            target=args.target, mode=args.mode, cpus=args.cpus, run_id=args.run_id,
        )
    else:
        res = inj.reset_all(restore_primary_upf=not args.no_ue_restore)

    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
