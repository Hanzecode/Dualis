[Your full name]
[Phone] · [Email] · [LinkedIn] · github.com/Hanzecode/Dualis

7 October 2026

Hiring Team — Infrastructure Engineer Placement (Job ID 77611)
NEXT, Head Office, Leicester

Dear Hiring Team,

I am applying for the 12-month Infrastructure Engineer Placement (July 2027 – July 2028). I am a BSc Computer Science with Artificial Intelligence student at the University of Leicester, and the part of engineering I enjoy most is the part that decides whether software actually runs: how it is built, shipped, secured and kept alive. Your description of wanting people who understand "how systems work, and how they might break" is how I already approach my own work.

My main project, Dualis, is a paper-trading platform built as separate services. A multithreaded C++ matching engine, with a flat-array order book for O(1) price-level updates beside a `std::map` book for FIFO matching and cancels, is linked over ZeroMQ to a Python execution layer that handles order sizing, pre-trade risk checks and a FastAPI backend. A second Python service runs a Polars ETL and a scikit-learn gradient-boosting model and passes signals across through a shared volume, and a React and TypeScript dashboard sits in front. Different languages, runtimes and failure modes made the infrastructure around it the real challenge.

I containerised it as five Docker Compose services. Multi-stage builds compile the C++ engine in a full toolchain image and ship only the binary and its runtime libraries, giving a 113 MB image. An nginx container serves the built React app and reverse-proxies `/api` to the Python service, so only one port is exposed, and the services find each other by name over Docker's internal network. I then deployed it to AWS with Terraform: an EC2 instance on a dynamically resolved Ubuntu 22.04 AMI, a gp3 volume, an imported SSH key, and a security group opening only SSH and HTTP to a single IP. I reviewed a saved plan before each apply and used `terraform destroy` to tear it down. An idempotent Ansible playbook, driven by an inventory that Terraform generates, installs Docker from the official repository, clones the code, copies secrets over SSH with `0600` permissions (never through Git or Terraform state), starts the stack, and polls the API until it answers.

Running on real infrastructure exposed problems my laptop had hidden, and fixing them taught me the most. A TimescaleDB constraint mismatch silently dropped every saved trade. Alpaca's one-connection limit failed without a single log line, so I added error logging. A fresh VM held the apt lock and broke the first Ansible run, so the playbook now waits for first-boot setup. My own network blocked outbound port 8000, which I diagnosed with `nc` and solved by putting the app behind nginx on port 80. On security I treated least privilege as the default: the ZeroMQ and database ports are never exposed, the API port was closed once nginx proxied it, and I caught Terraform's default `0777` permission on the generated inventory file and tightened it. I also wrote a README with run instructions and an explicit known-limitations section, because documentation that admits what does not work is more useful than documentation that does not.

Dualis is a single VM, not an enterprise estate, and I know there is a great deal about patching at scale, enterprise virtualisation and storage that I can only learn on a team with clear standards and senior engineers. What I can bring from day one is attention to detail, a habit of finding the cause rather than the symptom, and the ability to explain it clearly to both engineers and non-specialists. I would welcome the chance to discuss the placement.

Yours sincerely,

[Your full name]
