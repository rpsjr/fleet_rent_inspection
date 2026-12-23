# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import base64
from datetime import date, timedelta
import hashlib
import logging
import re

from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)


class FleetVehicleInspection(models.Model):
    _inherit = "fleet.vehicle.inspection"

    READONLY_STATES = {
        "confirmed": [("readonly", True)],
        "cancel": [("readonly", True)],
    }

    rent_id = fields.Many2one(
        "fleet.rent",
        string="Locação",
        ondelete="set null",
        index=True,
        track_visibility="onchange",
        states=READONLY_STATES,
        help="Contrato/Proposta de locação (fleet.rent) vinculado a esta vistoria.",
    )

    unsigned_laudo_pdf = fields.Binary(
        string="Laudo Gerado (.pdf)",
        attachment=False,
        readonly=True,
        copy=False,
        help="Versão original do Laudo de Vistória gerada para o locatário assinar.",
    )
    unsigned_laudo_hash = fields.Char(
        string="Hash SHA-256 do Laudo Gerado",
        readonly=True,
        copy=False,
        help="Hash SHA-256 dos bytes exatos do Laudo de Vistória gerado.",
    )
    unsigned_laudo_generated_at = fields.Datetime(
        string="Data de Geração do Laudo",
        readonly=True,
        copy=False,
    )

    signed_laudo_pdf = fields.Binary(
        string="Laudo Assinado gov.br (.pdf)",
        attachment=False,
        readonly=True,
        copy=False,
        help="Laudo de Vistória assinado digitalmente pelo locatário via gov.br.",
    )
    signed_laudo_filename = fields.Char(
        string="Arquivo do Laudo Assinado",
        readonly=True,
        copy=False,
    )
    govbr_signature_verified = fields.Boolean(
        string="Assinatura gov.br Verificada",
        readonly=True,
        copy=False,
        track_visibility="onchange",
    )
    govbr_signer_name = fields.Char(
        string="Assinado por (Nome)",
        readonly=True,
        copy=False,
    )
    govbr_signer_cpf = fields.Char(
        string="Assinado por (CPF)",
        readonly=True,
        copy=False,
    )
    govbr_signed_date = fields.Datetime(
        string="Data de Confirmação do Laudo Assinado",
        readonly=True,
        copy=False,
    )

    senatran_driver_indicated = fields.Boolean(
        string="Condutor Indicado no SENATRAN",
        readonly=True,
        copy=False,
    )
    senatran_status_message = fields.Text(
        string="Retorno SENATRAN",
        readonly=True,
        copy=False,
    )

    def get_image_attachments(self):
        """Retorna apenas os anexos de imagem da vistoria (evitando que PDFs quebrem tags <img> no QWeb)."""
        self.ensure_one()
        return self.env["ir.attachment"].search(
            [
                ("res_model", "=", "fleet.vehicle.inspection"),
                ("res_id", "=", self.id),
                ("mimetype", "ilike", "image/%"),
            ],
            order="id asc",
        )

    def action_check_all_items_inspected(self):
        """Verifica se todos os itens da vistoria foram inspecionados (result != 'todo')."""
        self.ensure_one()
        lines = self.inspection_line_ids
        total = len(lines)
        todo_lines = lines.filtered(lambda l: l.result == "todo")
        todo_names = [
            l.inspection_item_id.name or f"Item #{l.id}" for l in todo_lines
        ]
        return {
            "all_inspected": bool(total > 0 and len(todo_lines) == 0),
            "total": total,
            "inspected": total - len(todo_lines),
            "todo": len(todo_lines),
            "todo_items": todo_names,
        }

    def action_generate_laudo_pdf(self):
        """Verifica se todos os itens foram inspecionados, gera o PDF 'Laudo de Vistória',
        armazena o hash/binário para comparação futura e retorna o PDF em base64.
        """
        self.ensure_one()
        check = self.action_check_all_items_inspected()
        if not check["all_inspected"]:
            if check["total"] == 0:
                raise UserError(
                    _("A vistoria não possui itens cadastrados para inspeção.")
                )
            raise UserError(
                _(
                    "Não é possível gerar o Laudo de Vistória: ainda existem %s item(ns) pendente(s) de inspeção (%s)."
                )
                % (check["todo"], ", ".join(check["todo_items"][:5]))
            )

        report = self.env["ir.actions.report"].sudo().search(
            [
                ("model", "=", "fleet.vehicle.inspection"),
                "|",
                ("report_name", "=", "fleet.vehicle.inspection.printable_report"),
                ("name", "ilike", "Laudo de Vist"),
            ],
            limit=1,
        )
        if not report:
            report = self.env.ref(
                "fleet_rent_inspection.action_report_fleet_vehicle_inspection_laudo",
                raise_if_not_found=False,
            )
        if not report:
            raise UserError(
                _("Relatório 'Laudo de Vistória' não encontrado no sistema.")
            )

        pdf_bytes, _ext = report.sudo().render_qweb_pdf([self.id])
        pdf_b64 = base64.b64encode(pdf_bytes).decode("ascii")
        pdf_sha256 = hashlib.sha256(pdf_bytes).hexdigest()

        if self.state == "draft" or not self.unsigned_laudo_pdf:
            self.sudo().with_context(
                allow_confirmed_inspection_system_write=True
            ).write(
                {
                    "unsigned_laudo_pdf": pdf_b64,
                    "unsigned_laudo_hash": pdf_sha256,
                    "unsigned_laudo_generated_at": fields.Datetime.now(),
                }
            )

        placa = (
            (self.vehicle_id.license_plate or self.vehicle_id.name or "")
            .replace("/", "_")
            .strip()
        )
        filename = (
            f"Laudo_de_Vistoria_{placa}.pdf"
            if placa
            else f"Laudo_de_Vistoria_{self.id}.pdf"
        )
        return {
            "pdf_base64": pdf_b64,
            "sha256": pdf_sha256,
            "filename": filename,
        }

    def _register_driver_in_erp(self, driver_partner):
        """Define o locatário como condutor do veículo no ERP (fleet.vehicle)."""
        self.ensure_one()
        if not self.vehicle_id or not driver_partner:
            return False

        partner_vals = {}
        if "is_driver" in self.env["res.partner"]._fields and not driver_partner.is_driver:
            partner_vals["is_driver"] = True
        if partner_vals:
            driver_partner.sudo().write(partner_vals)

        self.vehicle_id.sudo().write({"driver_id": driver_partner.id})
        _logger.info(
            "Locatário %s (ID %s) registrado como condutor do veículo %s (ID %s) no ERP.",
            driver_partner.name,
            driver_partner.id,
            self.vehicle_id.license_plate or self.vehicle_id.name,
            self.vehicle_id.id,
        )
        return True

    def _extract_chave_from_text(self, text):
        """Extrai chaveIndicacao (ex: 0DJGSC) de uma string de mensagem/protocolo."""
        if not text:
            return None
        raw = str(text).strip()
        m = re.search(
            r"chaveIndicacao['\"\s:=]+([A-Za-z0-9_-]{4,40})",
            raw,
            re.IGNORECASE,
        )
        if m:
            return m.group(1).strip()
        if re.match(r"^[A-Z0-9]{5,20}$", raw):
            return raw
        return None

    def _is_chave_indicacao_required_error(self, exc):
        """Indica se a falha da exclusão por placa sugere exigência de chaveIndicacao
        (HTTP 400/422 ou menção à chave/campo obrigatório), evitando consultas desnecessárias ao histórico.
        """
        status_code = getattr(exc, "status_code", None)
        if status_code in (400, 422):
            return True
        err_lower = str(exc or "").lower()
        return any(
            token in err_lower
            for token in (
                "chaveindicacao",
                "chave de indica",
                "chave da indica",
                "chave",
                "obrigat",
                "(400)",
                "(422)",
            )
        )

    def _exclude_existing_driver_in_senatran(
        self, client, placa, cnpj_possuidor
    ):
        """Exclui o condutor atualmente indicado no SENATRAN quando a tentativa de nova
        indicação retornar erro de indicação ativa preexistente (otimizando custos de API).
        """
        self.ensure_one()
        local_keys = []
        last_error = None

        # 1. Busca primeiro chaves já gravadas localmente no Odoo (Custo Zero na API SERPRO)
        if self.vehicle_id:
            prev_rents = (
                self.env["fleet.rent"]
                .sudo()
                .search(
                    [
                        ("vehicle_id", "=", self.vehicle_id.id),
                        ("driver_reg_protocol", "!=", False),
                    ],
                    order="id desc",
                    limit=5,
                )
            )
            for r in prev_rents:
                k = self._extract_chave_from_text(r.driver_reg_protocol)
                if k and k not in local_keys:
                    local_keys.append(k)

            prev_insps = (
                self.env["fleet.vehicle.inspection"]
                .sudo()
                .search(
                    [
                        ("vehicle_id", "=", self.vehicle_id.id),
                        ("senatran_status_message", "!=", False),
                    ],
                    order="id desc",
                    limit=5,
                )
            )
            for insp in prev_insps:
                k = self._extract_chave_from_text(insp.senatran_status_message)
                if k and k not in local_keys:
                    local_keys.append(k)

        for key in local_keys:
            try:
                client.excluir_indicacao_principal_condutor(
                    {"placa": placa, "chaveIndicacao": key}
                )
                _logger.info(
                    "Condutor anterior excluído no SENATRAN usando chave local %s (placa %s).",
                    key,
                    placa,
                )
                return {
                    "excluded": True,
                    "key": key,
                    "source": "local",
                    "error": None,
                }
            except Exception as ex_local_err:
                last_error = str(ex_local_err)
                _logger.debug(
                    "Tentativa de exclusão com chave local %s da placa %s falhou: %s",
                    key,
                    placa,
                    ex_local_err,
                )

        # 2. Tenta exclusão direta apenas pela placa (1 chamada)
        try:
            client.excluir_indicacao_principal_condutor({"placa": placa})
            _logger.info(
                "Condutor anterior excluído no SENATRAN apenas pela placa %s.",
                placa,
            )
            return {
                "excluded": True,
                "key": None,
                "source": "placa",
                "error": None,
            }
        except Exception as ex_plate_err:
            last_error = str(ex_plate_err)
            if not self._is_chave_indicacao_required_error(ex_plate_err):
                _logger.warning(
                    "Exclusão direta por placa %s falhou sem indicar exigência de chaveIndicacao "
                    "(não consultando histórico para evitar bilhetagem extra): %s",
                    placa,
                    ex_plate_err,
                )
                return {
                    "excluded": False,
                    "key": None,
                    "source": "placa",
                    "error": last_error,
                }
            _logger.debug(
                "Exclusão direta por placa %s exigiu chaveIndicacao: %s",
                placa,
                ex_plate_err,
            )

        # 3. Somente se a exclusão por placa exigir chaveIndicacao (400/422),
        # consulta histórico no SENATRAN (1 janela de 60 dias por vez, até ~360 dias, parando ao excluir)
        today = date.today()
        windows = [
            (
                today - timedelta(days=(i * 60) + 59),
                today - timedelta(days=i * 60),
            )
            for i in range(6)
        ]
        for d_start, d_end in windows:
            try:
                hist = client.get_historico_indicacao_principal_condutor(
                    placa=placa,
                    identificacao_possuidor=cnpj_possuidor,
                    data_inicio=d_start.strftime("%Y-%m-%d"),
                    data_fim=d_end.strftime("%Y-%m-%d"),
                    omitir_excluidas=True,
                )
                items = (
                    hist
                    if isinstance(hist, list)
                    else (
                        hist.get("indicacoes")
                        or hist.get("content")
                        or hist.get("itens")
                        or hist.get("dados")
                        or ([hist] if hist.get("chaveIndicacao") else [])
                    )
                    if isinstance(hist, dict)
                    else []
                )
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    key = (
                        item.get("chaveIndicacao")
                        or item.get("codigoAutorizacao")
                        or item.get("chave")
                    )
                    if key and str(key).strip() not in local_keys:
                        key_str = str(key).strip()
                        try:
                            client.excluir_indicacao_principal_condutor(
                                {"placa": placa, "chaveIndicacao": key_str}
                            )
                            _logger.info(
                                "Condutor anterior excluído no SENATRAN via histórico (chaveIndicacao: %s, placa: %s).",
                                key_str,
                                placa,
                            )
                            return {
                                "excluded": True,
                                "key": key_str,
                                "source": "historico",
                                "error": None,
                            }
                        except Exception as ex_hist_del_err:
                            last_error = str(ex_hist_del_err)
            except Exception as hist_err:
                last_error = str(hist_err)
                _logger.debug(
                    "Aviso ao consultar histórico da placa %s (%s..%s): %s",
                    placa,
                    d_start,
                    d_end,
                    hist_err,
                )

        return {
            "excluded": False,
            "key": None,
            "source": "historico",
            "error": last_error,
        }

    def _register_driver_in_senatran(self, driver_partner):
        """Realiza a indicação do locatário como Principal Condutor do veículo no SENATRAN (e-Frotas).
        Para minimizar custos de bilhetagem na API SERPRO, tenta indicar diretamente primeiro e,
        somente se a indicação falhar devido à existência pretérita de condutor ativo, exclui o
        condutor anterior e reenvia a indicação.
        """
        self.ensure_one()
        vehicle = self.vehicle_id.sudo()
        if not vehicle or not driver_partner:
            return {
                "success": False,
                "message": _("Veículo ou condutor não informado."),
            }

        placa = (vehicle.license_plate or "").replace("-", "").strip().upper()
        cpf_condutor = re.sub(
            r"\D", "", driver_partner.l10n_br_cnpj_cpf or ""
        )

        if not placa:
            return {
                "success": False,
                "message": _("Veículo sem placa cadastrada para envio ao SENATRAN."),
            }
        if not cpf_condutor or len(cpf_condutor) != 11:
            return {
                "success": False,
                "message": _(
                    "CPF do condutor inválido ou ausente (%s) para indicação no SENATRAN."
                )
                % (driver_partner.l10n_br_cnpj_cpf or ""),
            }

        try:
            config = vehicle._get_efrotas_config()
            client = config.get_client(vehicle_id=vehicle.id)
            company_cnpj = re.sub(
                r"\D",
                "",
                (
                    vehicle.company_id.l10n_br_cnpj_cpf
                    or vehicle.company_id.partner_id.l10n_br_cnpj_cpf
                    or self.env.company.l10n_br_cnpj_cpf
                    or self.env.company.partner_id.l10n_br_cnpj_cpf
                    or ""
                ),
            )
            config_cnpj = re.sub(
                r"\D", "", config.cnpj_filial or config.cnpj or ""
            )
            # Prioriza o CNPJ da empresa em res.company (ex: 40772248000195)
            cnpj_possuidor = company_cnpj or config_cnpj

            payload = {
                "placaVeiculo": placa,
                "cpfPrincipalCondutor": cpf_condutor,
                "identificacaoPossuidor": cnpj_possuidor,
            }
            webhook_retried = False
            exclusion_retried = False
            while True:
                try:
                    res = client.inserir_indicacao_principal_condutor(payload)
                    break
                except Exception as exc_attempt:
                    resp_data = getattr(exc_attempt, "response_data", None)
                    resp_msg = ""
                    if isinstance(resp_data, dict):
                        resp_msg = " ".join(
                            str(v)
                            for v in (
                                resp_data.get("mensagem"),
                                resp_data.get("mensagemTecnica"),
                                resp_data.get("detail"),
                            )
                            if v
                        )
                    err_txt = f"{exc_attempt} {resp_msg}".lower()
                    if not webhook_retried and (
                        "webhook" in err_txt
                        or "entrega de eventos" in err_txt
                        or "autorizador" in err_txt
                        or "evento obrigatório" in err_txt
                        or "evento obrigatorio" in err_txt
                    ):
                        webhook_retried = True
                        _logger.info(
                            "Cadastrando automaticamente webhook e eventos no Autorizador e-Frotas antes de reenviar indicação de condutor..."
                        )
                        config.sudo().ensure_webhook_and_events_registered()
                        continue
                    if not exclusion_retried and (
                        "indicação ativa" in err_txt
                        or "indicacao ativa" in err_txt
                        or "já existe indicação" in err_txt
                        or "ja existe indicacao" in err_txt
                    ):
                        exclusion_retried = True
                        _logger.info(
                            "SENATRAN informou condutor ativo preexistente na placa %s; excluindo condutor anterior antes de reenviar...",
                            placa,
                        )
                        excl_res = self._exclude_existing_driver_in_senatran(
                            client=client,
                            placa=placa,
                            cnpj_possuidor=cnpj_possuidor,
                        )
                        if excl_res.get("excluded"):
                            continue
                        excl_detail = excl_res.get("error") or _(
                            "Nenhuma indicação ativa encontrada para exclusão via API."
                        )
                        raise RuntimeError(
                            _(
                                "%s | Falha ao excluir indicação ativa anterior no SENATRAN: %s"
                            )
                            % (str(exc_attempt), excl_detail)
                        )
                    raise
            msg = (
                res.get("mensagem")
                or res.get("mensagemTecnica")
                or str(res)
                if isinstance(res, dict)
                else str(res)
            )
            protocol = (
                (
                    res.get("chaveIndicacao")
                    or res.get("protocolo")
                    or res.get("id")
                    or msg
                )
                if isinstance(res, dict)
                else str(res)
            )
            self.sudo().write(
                {
                    "senatran_driver_indicated": True,
                    "senatran_status_message": msg,
                }
            )
            return {
                "success": True,
                "message": msg or _("Indicação enviada com sucesso ao SENATRAN."),
                "protocol": str(protocol)[:120] if protocol else "",
                "response": res,
            }
        except Exception as exc:
            err_msg = str(exc)
            _logger.warning(
                "Aviso/erro ao indicar condutor %s para veículo %s no SENATRAN: %s",
                cpf_condutor,
                placa,
                err_msg,
            )
            self.sudo().write(
                {
                    "senatran_driver_indicated": False,
                    "senatran_status_message": err_msg,
                }
            )
            return {
                "success": False,
                "message": err_msg,
                "protocol": "",
            }

    def action_retry_senatran_driver_indication(self):
        """Botão para cadastrar automaticamente o Webhook no Autorizador e-Frotas e reenviar a indicação do condutor."""
        self.ensure_one()
        driver_partner = self.inspected_by or (
            self.rent_id.tenant_id if self.rent_id else False
        )
        if not driver_partner:
            raise UserError(
                _("Informe o locatário (Inspecionado por) antes de indicar no SENATRAN.")
            )
        self._register_driver_in_erp(driver_partner)
        try:
            config = self.vehicle_id.sudo()._get_efrotas_config()
            config.sudo().ensure_webhook_and_events_registered()
        except Exception as wh_exc:
            _logger.warning("Aviso ao garantir webhook antes da indicação: %s", wh_exc)

        res = self._register_driver_in_senatran(driver_partner)
        if self.rent_id and res.get("protocol"):
            self.rent_id.sudo().write({"driver_reg_protocol": res["protocol"]})
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("SENATRAN e-Frotas"),
                "message": res.get("message") or _("Processado"),
                "type": "success" if res.get("success") else "warning",
                "sticky": True,
                "next": {"type": "ir.actions.client", "tag": "reload"},
            },
        }

    def action_confirm_with_signed_report(
        self, signed_pdf_b64, filename=None, signer_info=None
    ):
        """Confirma a vistoria mediante o Laudo de Vistória assinado via gov.br,
        anexa o documento, define o locatário como condutor no ERP e aciona o SENATRAN.
        """
        self.ensure_one()
        if self.state != "draft":
            raise UserError(
                _("Vistoria confirmada não pode ser modificada.")
            )
        signer_info = signer_info or {}

        check = self.action_check_all_items_inspected()
        if not check["all_inspected"]:
            raise UserError(
                _(
                    "A vistoria não pode ser confirmada pois ainda há itens pendentes de inspeção."
                )
            )

        placa = (
            (self.vehicle_id.license_plate or self.vehicle_id.name or "")
            .replace("/", "_")
            .strip()
        )
        if not filename:
            filename = (
                f"Laudo_de_Vistoria_{placa}_assinado.pdf"
                if placa
                else f"Laudo_de_Vistoria_{self.id}_assinado.pdf"
            )

        driver_partner = self.inspected_by or (
            self.rent_id.tenant_id if self.rent_id else False
        )
        if not driver_partner:
            raise UserError(
                _("Nenhum locatário está vinculado a esta vistoria para validação da assinatura.")
            )

        tenant_cpf = re.sub(
            r"\D", "", driver_partner.l10n_br_cnpj_cpf or ""
        )
        signer_cpf_raw = signer_info.get("signer_cpf") or ""
        signer_cpf_clean = re.sub(r"\D", "", signer_cpf_raw)
        signer_name = signer_info.get("signer_name") or driver_partner.name or ""

        if not tenant_cpf:
            raise UserError(
                _("O locatário vinculado à vistoria (%s) não possui CPF cadastrado.")
                % (driver_partner.name or "")
            )
        if not signer_cpf_clean or signer_cpf_clean != tenant_cpf:
            raise UserError(
                _(
                    "O assinante do documento (%s - CPF %s) não é o locatário da vistoria (%s - CPF %s). "
                    "O Laudo de Vistória deve ser assinado pelo próprio locatário."
                )
                % (
                    signer_name or "-",
                    signer_cpf_clean or _("não identificado"),
                    driver_partner.name or "-",
                    tenant_cpf,
                )
            )
        signer_cpf = signer_cpf_clean

        # 1. Atualiza campos do laudo assinado e confirma a vistoria
        self.sudo().write(
            {
                "signed_laudo_pdf": signed_pdf_b64,
                "signed_laudo_filename": filename,
                "govbr_signature_verified": True,
                "govbr_signer_name": signer_name,
                "govbr_signer_cpf": signer_cpf,
                "govbr_signed_date": fields.Datetime.now(),
            }
        )

        if self.state == "draft":
            self.sudo().button_confirm()

        # 2. Cria anexo do PDF assinado e registra no chatter da vistoria
        att_vals = {
            "name": filename,
            "type": "binary",
            "datas": signed_pdf_b64,
            "res_model": "fleet.vehicle.inspection",
            "res_id": self.id,
            "mimetype": "application/pdf",
        }
        attachment = self.env["ir.attachment"].sudo().create(att_vals)

        # 3. Define o locatário como condutor no ERP (fleet.vehicle)
        driver_partner = self.inspected_by or (
            self.rent_id.tenant_id if self.rent_id else False
        )
        erp_driver_ok = False
        if driver_partner:
            erp_driver_ok = self._register_driver_in_erp(driver_partner)

        # 4. Atribui condução no SENATRAN (e-Frotas)
        senatran_res = {"success": False, "message": _("Não executado")}
        if driver_partner:
            senatran_res = self._register_driver_in_senatran(driver_partner)

        # 5. Atualiza o contrato/locação (fleet.rent) vinculado, se houver
        rent = self.rent_id.sudo() if self.rent_id else False
        if not rent and self.vehicle_id and driver_partner:
            rent = (
                self.env["fleet.rent"]
                .sudo()
                .search(
                    [
                        ("vehicle_id", "=", self.vehicle_id.id),
                        ("tenant_id", "=", driver_partner.id),
                        (
                            "state",
                            "in",
                            [
                                "contract_signed",
                                "waiting_inspection",
                                "inspected",
                                "waiting_senatran",
                                "driver_registered",
                                "waiting_deposit",
                            ],
                        ),
                    ],
                    order="id desc",
                    limit=1,
                )
            )
            if not rent:
                rent = (
                    self.env["fleet.rent"]
                    .sudo()
                    .search(
                        [
                            ("vehicle_id", "=", self.vehicle_id.id),
                            ("tenant_id", "=", driver_partner.id),
                            ("state", "not in", ["close", "cancel", "cancelled"]),
                        ],
                        order="id desc",
                        limit=1,
                    )
                )
            if rent:
                self.sudo().write({"rent_id": rent.id})

        deposit_inv = False
        if rent:
            rent_Attachment = (
                self.env["ir.attachment"]
                .sudo()
                .create(
                    {
                        "name": filename,
                        "type": "binary",
                        "datas": signed_pdf_b64,
                        "res_model": "fleet.rent",
                        "res_id": rent.id,
                        "mimetype": "application/pdf",
                    }
                )
            )
            if rent.state in ("contract_signed", "waiting_inspection"):
                rent.action_confirm_inspected()
            elif hasattr(rent, "_schedule_activity_for_internal_followers"):
                tenant_label = (
                    rent.tenant_id.name
                    if rent.tenant_id
                    else (rent.name or "")
                )
                rent._schedule_activity_for_internal_followers(
                    summary=_("Vistoria concluída pelo locatário (%s)")
                    % tenant_label,
                    note=_(
                        "<p>O locatário <b>%s</b> concluiu e enviou a vistoria assinada <b>%s</b> na locação <b>%s</b>.</p>"
                    )
                    % (tenant_label, self.name or "", rent.name or ""),
                )

            if rent.state == "inspected":
                rent.with_context(
                    skip_senatran_indication=True
                ).action_indicate_driver_senatran()
            if senatran_res.get("protocol"):
                rent.write({"driver_reg_protocol": senatran_res["protocol"]})

            # 6. Gera, lança e envia por e-mail a fatura caução (account.move)
            try:
                if hasattr(rent, "action_generate_and_send_deposit_invoice"):
                    deposit_inv = rent.action_generate_and_send_deposit_invoice(
                        update_state=(rent.state == "driver_registered")
                    )
                elif (rent.deposit_amt or 0.0) >= 1:
                    rent.action_deposite_receive()
                    deposit_inv = rent.invoice_id
                    if deposit_inv and hasattr(
                        rent, "_post_and_send_deposit_invoice"
                    ):
                        rent._post_and_send_deposit_invoice(deposit_inv)
            except Exception as dep_err:
                _logger.warning(
                    "Aviso ao gerar/lançar/enviar fatura caução da locação %s: %s",
                    rent.name or rent.id,
                    dep_err,
                )

            deposit_status_txt = (
                _("%s (Lançada e enviada por e-mail)")
                % (deposit_inv.name or deposit_inv.id)
                if deposit_inv
                else _("Não aplicável / Já existente")
            )

            rent_msg = _(
                "<b>Vistoria de Abertura Confirmada (%s)</b><br/>"
                "<ul>"
                "<li><b>Laudo Assinado (gov.br):</b> %s</li>"
                "<li><b>Assinante:</b> %s (%s)</li>"
                "<li><b>Condutor registrado no ERP:</b> %s</li>"
                "<li><b>Indicação SENATRAN (e-Frotas):</b> %s (%s)</li>"
                "<li><b>Fatura Caução:</b> %s</li>"
                "</ul>"
            ) % (
                self.name,
                filename,
                signer_name or "-",
                signer_cpf or "-",
                _("Sim") if erp_driver_ok else _("Não"),
                _("Enviada") if senatran_res.get("success") else _("Pendente / Aviso"),
                senatran_res.get("message") or "-",
                deposit_status_txt,
            )
            rent.message_post(
                body=rent_msg,
                attachment_ids=[rent_Attachment.id],
            )

        insp_msg = _(
            "<b>Vistoria confirmada mediante Laudo Assinado gov.br</b><br/>"
            "<ul>"
            "<li><b>Arquivo:</b> %s</li>"
            "<li><b>Assinante gov.br:</b> %s (CPF: %s)</li>"
            "<li><b>Condutor definido no ERP:</b> %s</li>"
            "<li><b>SENATRAN (e-Frotas):</b> %s</li>"
            "</ul>"
        ) % (
            filename,
            signer_name or "-",
            signer_cpf or "-",
            driver_partner.name if (erp_driver_ok and driver_partner) else "-",
            senatran_res.get("message") or "-",
        )
        self.sudo().message_post(
            body=insp_msg,
            attachment_ids=[attachment.id],
        )

        return {
            "success": True,
            "inspection_id": self.id,
            "state": self.state,
            "rent_id": rent.id if rent else False,
            "rent_state": rent.state if rent else False,
            "erp_driver_registered": erp_driver_ok,
            "senatran": senatran_res,
            "deposit_invoice_id": deposit_inv.id if deposit_inv else False,
            "deposit_invoice_name": deposit_inv.name if deposit_inv else False,
        }

    def _is_confirmed_modification_blocked(self):
        """Retorna True quando modificações em vistorias confirmadas devem ser bloqueadas.

        Bloqueia apenas acessos originados do app externo de vistoria (ou usuários
        sem perfil de administrador de frota), mantendo livre a edição/cancelamento/
        exclusão pelo administrador do módulo fleet (fleet.fleet_group_manager)
        na UI interna do Odoo.
        """
        if self.env.su or self.env.context.get(
            "allow_confirmed_inspection_system_write"
        ):
            return False

        if self.env.context.get("from_external_inspection_app"):
            return True

        ext_user_param = (
            self.env["ir.config_parameter"]
            .sudo()
            .get_param(
                "vehicle_inspection_app.odoo_user",
                "inspectionapp@babur.com.br",
            )
            or ""
        )
        ext_logins = {
            login.strip().lower()
            for login in ext_user_param.split(",")
            if login.strip()
        }
        current_login = (self.env.user.login or "").strip().lower()
        if current_login and current_login in ext_logins:
            return True

        if (
            self.env.uid != SUPERUSER_ID
            and not self.env.user.has_group("fleet.fleet_group_manager")
            and not self.env.user.has_group("base.group_system")
        ):
            return True

        return False

    def button_cancel(self):
        if self._is_confirmed_modification_blocked():
            if any(rec.state == "confirmed" for rec in self):
                raise UserError(
                    _("Vistoria confirmada não pode ser cancelada ou modificada.")
                )
        return super(FleetVehicleInspection, self).button_cancel()

    def write(self, vals):
        allowed_system_fields = {
            "senatran_driver_indicated",
            "senatran_status_message",
            "rent_id",
            "message_main_attachment_id",
        }
        if self._is_confirmed_modification_blocked():
            if any(rec.state == "confirmed" for rec in self):
                disallowed = set(vals.keys()) - allowed_system_fields
                if disallowed:
                    raise UserError(
                        _("Vistoria confirmada não pode ser modificada.")
                    )
        return super(FleetVehicleInspection, self).write(vals)

    def unlink(self):
        if self._is_confirmed_modification_blocked():
            if any(rec.state == "confirmed" for rec in self):
                raise UserError(
                    _("Vistoria confirmada não pode ser excluída.")
                )
        return super(FleetVehicleInspection, self).unlink()


class FleetVehicleInspectionLine(models.Model):
    _inherit = "fleet.vehicle.inspection.line"

    def _is_confirmed_modification_blocked(self):
        return self.env[
            "fleet.vehicle.inspection"
        ]._is_confirmed_modification_blocked()

    def action_item_success(self):
        if self._is_confirmed_modification_blocked():
            if any(line.inspection_id.state == "confirmed" for line in self):
                raise UserError(
                    _("Vistoria confirmada não pode ser modificada.")
                )
        return super(FleetVehicleInspectionLine, self).action_item_success()

    def action_item_failure(self):
        if self._is_confirmed_modification_blocked():
            if any(line.inspection_id.state == "confirmed" for line in self):
                raise UserError(
                    _("Vistoria confirmada não pode ser modificada.")
                )
        return super(FleetVehicleInspectionLine, self).action_item_failure()

    @api.model_create_multi
    def create(self, vals_list):
        if self._is_confirmed_modification_blocked():
            insp_ids = [
                v.get("inspection_id")
                for v in vals_list
                if v.get("inspection_id")
            ]
            if insp_ids:
                confirmed = (
                    self.env["fleet.vehicle.inspection"]
                    .sudo()
                    .search_count(
                        [("id", "in", insp_ids), ("state", "=", "confirmed")]
                    )
                )
                if confirmed:
                    raise UserError(
                        _("Vistoria confirmada não pode ser modificada.")
                    )
        return super(FleetVehicleInspectionLine, self).create(vals_list)

    def write(self, vals):
        if self._is_confirmed_modification_blocked():
            if any(line.inspection_id.state == "confirmed" for line in self):
                raise UserError(
                    _("Vistoria confirmada não pode ser modificada.")
                )
        return super(FleetVehicleInspectionLine, self).write(vals)

    def unlink(self):
        if self._is_confirmed_modification_blocked():
            if any(line.inspection_id.state == "confirmed" for line in self):
                raise UserError(
                    _("Vistoria confirmada não pode ser modificada.")
                )
        return super(FleetVehicleInspectionLine, self).unlink()
