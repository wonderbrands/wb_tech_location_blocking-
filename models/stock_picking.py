# -*- coding: utf-8 -*-
from odoo import models, fields, api
from odoo.exceptions import UserError
import logging

_logger = logging.getLogger(__name__)

class StockPicking(models.Model):
    _inherit = 'stock.picking'

    location_id = fields.Many2one(
        'stock.location',
        domain="[('usage', '!=', 'view'), ('complete_name', 'not ilike', 'Bloqueado')]"
    )
    location_dest_id = fields.Many2one(
        'stock.location',
        domain="[('usage', '!=', 'view'), ('complete_name', 'not ilike', 'Bloqueado')]"
    )

    def _get_comex_quarantine_po(self):
        self.ensure_one()
        if self.picking_type_id.name not in ('Rackeo', 'Rackeos'):
            return False
        clean_origin = self.origin.replace('COMEX: ', '') if self.origin else ''
        po = self.env['purchase.order'].search([('name', '=', clean_origin)], limit=1)
        return po if po and not po.check_commertial else False

    def _get_cuarentena_parent(self):
        cuarentena_parent = self.env['stock.location'].sudo().search(
            [('complete_name', '=', 'WH/Cuarentena')], limit=1
        )
        if not cuarentena_parent:
            cuarentena_parent = self.env['stock.location'].sudo().search([
                ('name', '=', 'Cuarentena'),
                ('location_id.name', '=', 'WH'),
            ], limit=1)
        return cuarentena_parent

    def _can_preblock_rackeo_destination(self, loc, moves_for_loc):
        if not loc or loc.usage != 'internal' or loc.original_parent_id:
            return False
        quants = self.env['stock.quant'].sudo().search([
            ('location_id', '=', loc.id),
            ('quantity', '>', 0),
        ])
        if quants:
            is_n1 = bool(loc.name and loc.name.upper().endswith('N1'))
            if not is_n1:
                return False
            existing_product_ids = set(quants.mapped('product_id').ids)
            for move in moves_for_loc:
                if move.product_id.id not in existing_product_ids:
                    return False
        return True

    def _restore_preblocked_locations(self, preblocked_records):
        for loc, orig_parent_id in preblocked_records:
            if loc.exists() and loc.original_parent_id.id == orig_parent_id:
                loc.sudo().with_context(
                    skip_history_write=True,
                    skip_madkting_stock_webhook=True,
                ).write({
                    'location_id': orig_parent_id,
                    'original_parent_id': False,
                })

    def button_validate(self):
        quarantine_pos = {}
        for picking in self:
            po = picking._get_comex_quarantine_po()
            if po:
                quarantine_pos[picking.id] = po

        cuarentena_parent = self._get_cuarentena_parent() if quarantine_pos else False
        preblocked_by_picking = {}
        all_preblocked = []

        if quarantine_pos:
            if not cuarentena_parent:
                _logger.warning("Cuarentena parent location not found. Cannot pre-block locations.")
            else:
                for picking in self:
                    po = quarantine_pos.get(picking.id)
                    if not po:
                        continue
                    active_moves = picking.move_ids.filtered(
                        lambda m: getattr(m, 'quantity', getattr(m, 'quantity_done', 0.0)) > 0
                    )
                    candidate_moves = active_moves or picking.move_ids.filtered(
                        lambda m: m.state not in ('done', 'cancel')
                    )
                    picking_preblocked = []
                    for loc in candidate_moves.mapped('location_dest_id'):
                        moves_for_loc = candidate_moves.filtered(lambda m: m.location_dest_id.id == loc.id)
                        if picking._can_preblock_rackeo_destination(loc, moves_for_loc):
                            orig_parent_id = loc.location_id.id
                            loc.sudo().with_context(
                                skip_history_write=True,
                                skip_madkting_stock_webhook=True,
                            ).write({
                                'location_id': cuarentena_parent.id,
                                'block_reason_type': 'cuarentena',
                                'block_reason': f"Bloqueo automático COMEX por falta de Vo.Bo. (PO: {po.name})",
                                'original_parent_id': orig_parent_id,
                            })
                            pair = (loc, orig_parent_id)
                            picking_preblocked.append(pair)
                            all_preblocked.append(pair)
                    if picking_preblocked:
                        preblocked_by_picking[picking.id] = picking_preblocked

                if all_preblocked:
                    preblocked_locs = self.env['stock.location'].browse([loc.id for loc, _ in all_preblocked])
                    preblocked_locs.flush_recordset(['location_id', 'parent_path'])

        if all_preblocked:
            try:
                res = super(StockPicking, self.with_context(skip_blocking_check=True)).button_validate()
            except Exception:
                self._restore_preblocked_locations(all_preblocked)
                raise
        else:
            res = super(StockPicking, self).button_validate()

        for picking in self:
            po = quarantine_pos.get(picking.id)
            if not po:
                continue

            picking_preblocked = preblocked_by_picking.get(picking.id, [])
            if picking.state != 'done':
                if picking_preblocked:
                    self._restore_preblocked_locations(picking_preblocked)
                continue

            active_moves = picking.move_ids.filtered(
                lambda m: getattr(m, 'quantity', getattr(m, 'quantity_done', 0.0)) > 0
            )
            actual_dest_locs = active_moves.mapped('location_dest_id')
            actual_dest_ids = set(actual_dest_locs.ids)

            unused_preblocked = [
                (loc, orig_pid) for loc, orig_pid in picking_preblocked if loc.id not in actual_dest_ids
            ]
            if unused_preblocked:
                self._restore_preblocked_locations(unused_preblocked)

            kept_preblocked_ids = {
                loc.id for loc, _ in picking_preblocked if loc.id in actual_dest_ids
            }

            if not cuarentena_parent:
                cuarentena_parent = self._get_cuarentena_parent()
            if not cuarentena_parent:
                _logger.warning("Cuarentena parent location not found. Cannot block locations.")
                continue

            block_reason = f"Bloqueo automático COMEX por falta de Vo.Bo. (PO: {po.name})"
            for loc in actual_dest_locs:
                if loc.id in kept_preblocked_ids:
                    self.env['stock.location.block.history'].create({
                        'location_id': loc.id,
                        'event_type': 'block',
                        'block_reason_type': 'cuarentena',
                        'block_reason': block_reason,
                        'date': fields.Datetime.now(),
                        'user_id': self.env.user.id,
                        'comment': f"Bloqueo automático de ubicación tras validación de rackeo (PO: {po.name}).",
                    })
                elif loc.usage == 'internal' and not loc.original_parent_id:
                    loc.sudo().with_context(skip_history_write=True).write({
                        'location_id': cuarentena_parent.id,
                        'block_reason_type': 'cuarentena',
                        'block_reason': block_reason,
                        'original_parent_id': loc.location_id.id,
                    })
                    self.env['stock.location.block.history'].create({
                        'location_id': loc.id,
                        'event_type': 'block',
                        'block_reason_type': 'cuarentena',
                        'block_reason': block_reason,
                        'date': fields.Datetime.now(),
                        'user_id': self.env.user.id,
                        'comment': f"Bloqueo automático de ubicación tras validación de rackeo (PO: {po.name}).",
                    })

        return res
