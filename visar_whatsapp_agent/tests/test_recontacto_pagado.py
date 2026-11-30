# -*- coding: utf-8 -*-
"""Chat real del 23-nov-2026: el recontacto le salio a quien ya habia pagado.

La clienta empezo por una valoracion que no era (lead sin grupo), cambio a
fumigacion (lead nuevo, con grupo), pago, y al dia siguiente el primer lead -en
«Nuevo» y sin grupo- le pregunto si todavia le interesaba.

  1. La charla que empezo sin servicio reusa su lead al elegirlo.
  2. Una orden confirmada despues de abrir el lead cancela el recontacto,
     aunque haya caido en otro lead del mismo telefono.
"""
from odoo import fields
from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged('post_install', '-at_install')
class TestRecontactoPagado(TransactionCase):

    WA = '5219990004411'
    NAT = '9990004411'

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Tools = cls.env['visar.agent.tools']
        cls.Lead = cls.env['crm.lead']
        cls.Outbox = cls.env['visar.wa.lead.message']
        cls.team = cls.env.ref('visar_crm.crm_team_whatsapp')
        cls.env['visar.followup.config'].search([]).unlink()
        cls.env['visar.followup.config'].create({
            'name': 'Test', 'delay_minutes': 360,
            'window_start_hour': 0, 'window_end_hour': 24})
        cls.group = cls.env['visar.service.group'].create({
            'name': 'Test Fumigacion', 'code': 'TST_FUM_PAG'})
        cls.env['visar.service.dimension'].create({
            'name': 'Interior', 'code': 'TST_INT_PAG', 'group_id': cls.group.id})
        cls.partner = cls.env['res.partner'].create({
            'name': 'Clienta Prueba', 'phone': '+52 999 000 4411'})
        cls.product = cls.env['product.product'].create({
            'name': 'Servicio prueba', 'type': 'service', 'list_price': 1000})

    def _lead_sin_grupo(self):
        res = self.Tools.agent_track_interest({
            'phone': self.WA, 'context': {'etapa': 'pregunto', 'wa_id': self.WA}})
        lead = self.Lead.browse(res['lead_id'])
        self.assertFalse(lead.visar_service_group_id)
        return lead

    def _vence(self, lead):
        lead.write({'visar_wa_followup_state': 'scheduled',
                    'visar_wa_followup_due': fields.Datetime.from_string(
                        '2020-01-01 00:00:00')})

    def _orden_confirmada(self, lead=None):
        orden = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'opportunity_id': lead.id if lead else False,
            'order_line': [(0, 0, {'product_id': self.product.id,
                                   'product_uom_qty': 1})],
        })
        # Confirmar de verdad pide la lista de precios de la zona; aqui solo
        # importa el estado y la fecha que deja la confirmacion.
        orden.write({'state': 'sale', 'date_order': fields.Datetime.now()})
        return orden

    # --- 1. Un lead por charla ----------------------------------------------

    def test_elegir_el_servicio_reusa_el_lead_sin_grupo(self):
        previo = self._lead_sin_grupo()
        res = self.Tools.agent_track_lead({
            'phone': self.WA, 'service_code': 'TST_INT_PAG'})
        self.assertEqual(res['lead_id'], previo.id)
        self.assertFalse(res['created'])
        self.assertEqual(previo.visar_service_group_id, self.group)
        self.assertEqual(self.Lead.search_count([
            ('visar_wa_phone_norm', '=', self.NAT),
            ('team_id', '=', self.team.id)]), 1)

    def test_un_lead_sin_grupo_ya_avanzado_no_se_reusa(self):
        previo = self._lead_sin_grupo()
        previo.stage_id = self.env.ref('visar_crm.crm_stage_wa_programado')
        res = self.Tools.agent_track_lead({
            'phone': self.WA, 'service_code': 'TST_INT_PAG'})
        self.assertNotEqual(res['lead_id'], previo.id)
        self.assertFalse(previo.visar_service_group_id)

    # --- 2. Pago en otro lead -----------------------------------------------

    def test_pagar_en_otro_lead_cancela_el_recontacto(self):
        huerfano = self._lead_sin_grupo()
        huerfano.partner_id = self.partner
        otro = self.Lead.create({
            'name': 'otro', 'type': 'opportunity', 'team_id': self.team.id,
            'visar_wa_phone_norm': self.NAT,
            'visar_service_group_id': self.group.id})
        self._orden_confirmada(otro)
        self._vence(huerfano)

        self.Lead._visar_wa_cron_followup()

        self.assertEqual(huerfano.visar_wa_followup_state, 'skipped')
        self.assertEqual(huerfano.visar_wa_followup_skip_code, 'pagado')
        self.assertFalse(self.Outbox.search([('lead_id', '=', huerfano.id)]))

    def test_por_telefono_aunque_el_lead_no_tenga_cliente(self):
        huerfano = self._lead_sin_grupo()
        huerfano.partner_id = False
        otro = self.Lead.create({
            'name': 'otro', 'type': 'opportunity', 'team_id': self.team.id,
            'visar_wa_phone_norm': self.NAT})
        self._orden_confirmada(otro)
        self._vence(huerfano)
        self.Lead._visar_wa_cron_followup()
        self.assertEqual(huerfano.visar_wa_followup_skip_code, 'pagado')

    def test_una_orden_de_antes_no_lo_cancela(self):
        orden = self._orden_confirmada()
        orden.date_order = fields.Datetime.from_string('2020-01-01 00:00:00')
        lead = self._lead_sin_grupo()
        lead.partner_id = self.partner
        self._vence(lead)
        self.Lead._visar_wa_cron_followup()
        self.assertEqual(lead.visar_wa_followup_state, 'queued')

    def test_una_cotizacion_sin_pagar_no_lo_cancela(self):
        lead = self._lead_sin_grupo()
        lead.partner_id = self.partner
        self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'order_line': [(0, 0, {'product_id': self.product.id,
                                   'product_uom_qty': 1})]})
        self._vence(lead)
        self.Lead._visar_wa_cron_followup()
        self.assertEqual(lead.visar_wa_followup_state, 'queued')
