# -*- coding: utf-8 -*-


def migrate(cr, version):
    """Invoice status is Invoiced only when a linked invoice is posted."""
    cr.execute("""
        UPDATE stock_picking sp
           SET inv_status = 'pending'
         WHERE COALESCE(sp.is_standalone_delivery, FALSE) = TRUE
           AND sp.inv_status = 'invoiced'
           AND NOT EXISTS (
                SELECT 1
                  FROM account_move_standalone_picking_rel rel
                  JOIN account_move am ON am.id = rel.move_id
                 WHERE rel.picking_id = sp.id
                   AND am.state = 'posted'
           )
    """)
