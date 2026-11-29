FROM python:3.13-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY erp_agent ./erp_agent
COPY scripts ./scripts

ENV ERP_DB=/data/erp.db ERP_OUTPUT=/data/output ERP_AGENT_STATE=/data/agent_state.db
VOLUME /data
EXPOSE 8000

CMD ["uvicorn", "erp_agent.api:app", "--host", "0.0.0.0", "--port", "8000"]
